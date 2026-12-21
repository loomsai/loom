"""Per-content-class windows: the window size, in the serving embedder's tokens, each
content class's default should be, measured against the character windows it replaces.

For each content class (prose, code, tables, chat, transcript, cjk) the run ingests the
class's documents once per arm into a fresh bench namespace and scores `knowledge.search`
on the class's queries (nDCG@10 and recall@10, `beir_knowledge.score`):

* `today`: a baseline server of the last release before token windows, which cuts every
  document into 1,500-character windows, a new one every 1,230 characters;
* one arm per size (`--sizes`, default 256, 320, 400 and 512 tokens), on the candidate
  server with the class's window setting at that size, and the cjk window too for code,
  tables, chat and transcript, whose CJK text the server would otherwise window at the
  smaller of the two. A size the candidate refuses as past its embedder's limit less 10% is
  dropped, and the record names it.

A size passes a class when the paired bootstrap's lower bound against `today`, over the
class's queries (`bench._gate.paired_score_gate`, each query its own cluster), is above
-3 points on nDCG@10 and on recall@10. The class's default is the passing size with the
best nDCG@10, the smaller on a tie. A class where no size passes keeps the catalog's
default, and so does a class with fewer than 300 queries, whose verdict is withheld and
whose arms are not run. Then the replies `loom_search` gives at the chosen sizes, weighted
by each class's queries, must be at most 10% longer than at `today`: the whole text of each
reply, so a change of the reply's format between the two builds counts too, and the record
gives the characters of the windows the replies carry beside it. The record also gives
each default's characters per window step: the mean characters of the windows its searches
returned, times `knowledge_window_stride_share`.

Inputs are BEIR directories (`corpus.jsonl`, `queries.jsonl`, `qrels/test.tsv`):

* `--corpus CLASS=DIR`, once per class: documents of that class. `content_class` must put
  at least 90% of them in the class, judged as a text write is judged: on the text, the
  address (a code corpus's ids carry their file extension) and the discussion kind, which
  the run writes into each document of a chat or transcript corpus;
* `--replay DIR`: the replay set `export-replay` writes from a parity recording, outside the
  repository. Each document is in the class `content_class` gives it, and each query in the
  class of its highest-graded document, judged on that class's documents alone.

Each class needs at least 1,000 documents across both. A text write carries no turn map, so
chat and transcript windows are cut at text boundaries, not at turns. The run needs two
servers that embed with the same model at the same width, the baseline cutting the
character windows above, and an admin token for each (`--token-env`,
`--baseline-token-env`): it sets the candidate's window settings, each put back as it was
when its class ends however the run ends, mints one search token per arm and erases each
arm's namespace when the arm ends. It writes the record after each class, marked partial
until the last.

    PYTHONPATH=$PWD .venv/bin/python bench/window_classes.py export-replay \\
        --recording recording.jsonl --id-map idmap.csv --base-url "$LOOM_BASE_URL" \\
        --org acme --out /secure/replay
    PYTHONPATH=$PWD .venv/bin/python bench/window_classes.py run \\
        --base-url http://localhost:7790 --baseline-url http://localhost:7791 --org bench \\
        --replay /secure/replay --corpus prose=bench/datasets/beir/scifact --corpus code=... \\
        --out bench/out/window_classes.json
    PYTHONPATH=$PWD .venv/bin/python bench/window_classes.py report \\
        bench/out/window_classes.json

The record holds figures only, never a document, a query or an address, and so do the lines
the run logs. Exit codes: 0 done; 1 a run that failed after it started, with the record of
the classes it finished; 2 an input refused; 3 a window setting not in force within 30 s;
4 replies past the bound, with the record written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Final, cast

import httpx

from bench._gate import (
    DEFAULT_BAND_PP,
    FEW_CLUSTERS,
    GateResult,
    Verdict,
    WithheldResult,
    paired_score_gate,
)
from bench._http import post_json
from bench.beir_knowledge import URI_PREFIX, corpus_tag, ingest, load, read_qrels, search
from bench.bench_namespaces import SyncPost, erase_on_exit_sync
from bench.knowledge_retrieval import check_corpus, require_real_embedder
from bench.quality import run_metadata
from server.knowledge.app.window_settings import setting_name
from server.knowledge.domain.content_class import CONTENT_CLASSES, ContentClass, content_class
from server.knowledge.domain.discussion import discussion_kind
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY

ROOT = Path(__file__).resolve().parents[1]

CLASSES: Final = CONTENT_CLASSES
CANDIDATE_TOKENS: Final = (256, 320, 400, 512)  # not a setting: `--sizes` overrides it
MIN_CLASS_DOCS: Final = 1_000  # not a setting: a class's documents, replay and public
MIN_CLASS_QUERIES: Final = 300  # not a setting: fewer withholds the class's verdict
MARGIN_PP: Final = -3.0  # not a setting: the non-inferiority margin, in points
REPLY_GROWTH_MAX: Final = 1.10  # not a setting: replies at the defaults over today's
CLASS_AGREEMENT_MIN: Final = 0.9  # not a setting: a public corpus's share in its class
SETTLE_S: Final = 30.0  # not a setting: a window setting is in force within this
TODAY: Final = "today"  # the arm of the baseline server's character windows
GATED: Final = (("ndcg", "ndcg@10"), ("recall", "recall@10"))
WINDOW_PREFIX: Final = "knowledge_window_"  # the class window settings and the stride share
STRIDE_SHARE: Final = "knowledge_window_stride_share"
# The baseline's window settings and the character windows the defaults are measured
# against: 1,500 characters, a new one every 1,230.
CHUNK_PREFIX: Final = "knowledge_chunk_"
CHARACTER_WINDOWS: Final[Mapping[str, int]] = {
    "knowledge_chunk_size": 1500,
    "knowledge_chunk_stride": 1230,
}
REFRESH: Final = "runtime_overrides_refresh_seconds"
# The structural classes whose CJK text `content_class` puts in whichever of the class and
# cjk has the smaller window, the structural one on a tie: their arms set both windows.
CJK_TIED: Final[frozenset[ContentClass]] = frozenset({"code", "tables", "chat", "transcript"})
SEARCH_TOOL: Final = "loom_search"
TOOL_ATTEMPTS: Final = 4  # not a setting: tries of one `loom_search` call, transient failures
AGENT: Final = "window-classes"
ARM_TOKEN_TTL_DAYS: Final = 1
MANIFEST: Final = "replay.json"  # what export-replay wrote, beside the BEIR files
# Every class's window alike, as in a size arm, which sets the cjk window with a structural
# class's: CJK text of a structural class then takes that class.
EVEN: Final[Mapping[ContentClass, int]] = dict.fromkeys(CLASSES, 1)
# The metadata that makes a text write a discussion of each kind (`discussion_kind`).
DISCUSSION_METADATA: Final[Mapping[str, Mapping[str, str]]] = {
    "chat": {ITEM_TYPE_KEY: "issue_thread"},
    "meeting": {"ingested_format": "transcript"},
}
# The discussion kind every document of a corpus of these classes is written as.
LABEL_KINDS: Final[Mapping[str, str]] = {"chat": "chat", "transcript": "meeting"}

REFUSED: Final = 2
NOT_IN_FORCE: Final = 3
REPLIES_GROW: Final = 4


class Stop(Exception):
    """Ends a command with an exit code and the line that says why."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


@contextlib.contextmanager
def refusing() -> Iterator[None]:
    """A reused check's refusal (a SystemExit with its reason) as a refused input."""
    try:
        yield
    except SystemExit as e:
        raise Stop(REFUSED, str(e)) from e


# ---------------------------------------------------------------- the class sets


@dataclass
class ClassSet:
    """One class's documents (`knowledge.bulk_add` entries), queries and judgements."""

    docs: list[dict[str, Any]] = field(default_factory=list)
    queries: dict[str, str] = field(default_factory=dict)
    qrels: dict[str, dict[str, int]] = field(default_factory=dict)


def doc_id(doc: Mapping[str, Any]) -> str:
    return str(doc["source_uri"]).removeprefix(URI_PREFIX)


def class_of(doc: Mapping[str, Any]) -> ContentClass:
    """The class a text write of `doc` is windowed by, judged as the server judges it: on
    its text, its address (a text write stores no media type) and its discussion kind."""
    kind = discussion_kind(doc.get("metadata") or {})
    return content_class(doc["content"], budgets=EVEN, kind=kind, name=doc["source_uri"])


def labelled(
    label: str, root: Path
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict[str, int]]]:
    """`beir_knowledge.load` with every document and query id under `<label>/`, so two
    corpora that reuse an id stay apart."""
    with refusing():
        docs, queries, qrels = load(root)
    p = f"{label}/"
    return (
        [{**d, "source_uri": f"{URI_PREFIX}{p}{doc_id(d)}"} for d in docs],
        {p + q: text for q, text in queries.items()},
        {p + q: {p + d: g for d, g in judged.items()} for q, judged in qrels.items()},
    )


def as_discussions(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """`docs`, each a discussion of `kind` unless its metadata makes it one already."""
    marker = DISCUSSION_METADATA[kind]
    return [
        d
        if discussion_kind(d.get("metadata") or {})
        else {**d, "metadata": {**d.get("metadata", {}), **marker}}
        for d in docs
    ]


def check_agreement(label: str, docs: Sequence[Mapping[str, Any]]) -> None:
    """Refuse a public corpus that `content_class` puts in its label for less than
    CLASS_AGREEMENT_MIN of its documents: the server would window the rest as another
    class."""
    share = sum(class_of(d) == label for d in docs) / len(docs) if docs else 0.0
    if share < CLASS_AGREEMENT_MIN:
        raise Stop(
            REFUSED,
            f"the {label} corpus: content_class puts {share:.0%} of its {len(docs):,} "
            f"documents in {label}, under the {CLASS_AGREEMENT_MIN:.0%} a corpus needs",
        )


def query_class(
    judged: Mapping[str, int], classes: Mapping[str, ContentClass]
) -> ContentClass | None:
    """The class of the query's highest-graded relevant document among `classes`, the
    first in judgement order on a tie; None when it judges none of them relevant."""
    best, grade = None, 0
    for d, g in judged.items():
        if g > grade and d in classes:
            best, grade = classes[d], g
    return best


def class_sets(
    corpora: Mapping[ContentClass, Path], replay: Path | None
) -> dict[ContentClass, ClassSet]:
    """Each class's documents, queries and judgements from the public corpora and the
    replay set; refused when a class holds fewer than MIN_CLASS_DOCS documents."""
    sets = {c: ClassSet() for c in CLASSES}
    for label, root in corpora.items():
        docs, queries, qrels = labelled(label, root)
        if label in LABEL_KINDS:
            docs = as_discussions(docs, LABEL_KINDS[label])
        check_agreement(label, docs)
        s = sets[label]
        s.docs += docs
        s.queries |= queries
        s.qrels |= qrels
    if replay is not None:
        docs, queries, qrels = labelled("replay", replay)
        classes = {doc_id(d): class_of(d) for d in docs}
        for d in docs:
            sets[classes[doc_id(d)]].docs.append(d)
        for q, text in queries.items():
            if (c := query_class(qrels[q], classes)) is not None:
                sets[c].queries[q] = text
                # The arm holds the class's documents alone.
                sets[c].qrels[q] = {d: g for d, g in qrels[q].items() if classes.get(d) == c}
    for c, s in sets.items():
        if len(s.docs) < MIN_CLASS_DOCS:
            raise Stop(
                REFUSED,
                f"class {c} has {len(s.docs):,} documents; a class needs at least "
                f"{MIN_CLASS_DOCS:,}",
            )
    return sets


def replay_labels(replay: Path | None) -> str:
    """Where the replay set's judgements came from: `qrels`, or `baseline_top10` when
    they are the recorded top 10 of each query; `qrels` without a replay set."""
    if replay is None:
        return "qrels"
    try:
        return str(json.loads((replay / MANIFEST).read_text())["labels"])
    except (OSError, ValueError, KeyError) as e:
        raise Stop(REFUSED, f"{replay}: no readable {MANIFEST}; write it with export-replay") from e


# ---------------------------------------------------------------- the servers


class Server:
    """A server the run reads, writes or sets, through one client and one token."""

    def __init__(self, client: httpx.Client, base_url: str, token: str) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.token = token

    def post(self, path: str, body: dict[str, Any]) -> Any:
        # A resent bulk_add after a 5xx could write its batch twice.
        attempts = 1 if path.endswith("bulk_add") else 3
        url = f"{self.base_url}{path}"
        return post_json(
            self.client, url, body, token=self.token, attempts=attempts, timeout_s=300.0
        )

    def settings(self, prefix: str) -> dict[str, dict[str, Any]]:
        """The settings whose name starts with `prefix`, by name, as this server has them."""
        rows = self.post("/v1/admin/settings.list", {"prefix": prefix})["settings"]
        return {r["name"]: r for r in rows}

    def instrument(self) -> dict[str, Any]:
        """The server's embedding model, build and release; refused for a fake embedder."""
        r = self.client.get(f"{self.base_url}/v1/health", timeout=30)
        if r.status_code != 200:
            raise Stop(REFUSED, f"{self.base_url}/v1/health answered {r.status_code}: no run")
        health = r.json()
        out = {**run_metadata(health), "version": str(health.get("version") or "")}
        with refusing():
            require_real_embedder(out)
        return out


def same_embedder(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> str:
    """The one embedding model both servers embed with, at one width; refused when the
    model or its width differs."""
    a = (baseline["embedding_model"], baseline["embedding_dim"])
    b = (candidate["embedding_model"], candidate["embedding_dim"])
    if a != b:
        raise Stop(
            REFUSED,
            f"the baseline server embeds with {a[0]} at {a[1]} dimensions, the candidate "
            f"with {b[0]} at {b[1]}",
        )
    return str(b[0])


def window_rows(candidate: Server, baseline: Server) -> dict[str, dict[str, Any]]:
    """The candidate's window settings and stride share as they stand, by name; refused
    when the candidate lacks one or the baseline has any, since one must cut token windows
    and the other character windows, and when the baseline's are not CHARACTER_WINDOWS."""
    rows = candidate.settings(WINDOW_PREFIX)
    missing = [n for n in (*map(setting_name, CLASSES), STRIDE_SHARE) if n not in rows]
    if missing:
        raise Stop(
            REFUSED,
            f"the candidate server has no {', '.join(missing)}: run a build that cuts token "
            "windows",
        )
    if baseline.settings(WINDOW_PREFIX):
        raise Stop(REFUSED, "the baseline server cuts token windows: run the release before them")
    chunks = baseline.settings(CHUNK_PREFIX)
    found = {n: chunks.get(n, {}).get("value") for n in CHARACTER_WINDOWS}
    if found != CHARACTER_WINDOWS:
        have = ", ".join(f"{n} {v}" for n, v in found.items())
        want = " and ".join(map(str, CHARACTER_WINDOWS.values()))
        raise Stop(REFUSED, f"the baseline server has {have}, not {want}: clear its overrides")
    return rows


def spread_seconds(server: Server) -> float:
    """How long after a setting shows in force on the process that answers every process
    of `server` has it: one re-read interval of the overrides, at least the second each
    process waits, and a second for the re-read itself."""
    return max(1.0, float(server.settings(REFRESH)[REFRESH]["value"])) + 1.0


def past_limit(response: httpx.Response) -> int | None:
    """The bound a 422 `past_embedder_limit` refusal of a window setting names; None for
    any other answer."""
    if response.status_code != 422:
        return None
    try:
        detail = response.json().get("detail")
    except ValueError:
        return None
    if not isinstance(detail, dict) or detail.get("reason") != "past_embedder_limit":
        return None
    return int(detail["limit"])


def wait_in_force(
    server: Server,
    name: str,
    value: int,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Return once setting `name` is `value` in force on the server; stop the run when it
    is not within SETTLE_S."""
    deadline = clock() + SETTLE_S
    while (now := server.settings(name)[name]["value"]) != value:
        if clock() >= deadline:
            raise Stop(
                NOT_IN_FORCE, f"{name} is {now}, not {value}, {SETTLE_S:.0f} s after it was set"
            )
        sleep(1.0)


def set_windows(server: Server, names: Sequence[str], tokens: int, spread_s: float) -> int | None:
    """Set each window setting of `names` to `tokens` and wait until every process has
    them (`spread_seconds`); the bound the server names when it refuses `tokens` as past its
    embedder's limit, else None."""
    for name in names:
        try:
            server.post("/v1/admin/settings.set", {"name": name, "value": tokens})
        except httpx.HTTPStatusError as e:
            if (bound := past_limit(e.response)) is None:
                raise
            return bound
    for name in names:
        wait_in_force(server, name, tokens)
    time.sleep(spread_s)
    return None


def window_names(cls: ContentClass) -> list[str]:
    """The window settings a size arm of `cls` sets: its own, and the cjk window for a
    CJK_TIED class, so that its CJK text takes the arm's size too."""
    return [setting_name(cls), setting_name("cjk")] if cls in CJK_TIED else [setting_name(cls)]


@contextlib.contextmanager
def restored(server: Server, row: Mapping[str, Any]) -> Iterator[None]:
    """Put the setting `row` describes back as `row` has it when the block exits, however
    it exits: its override set again, else cleared. A failure prints the command that
    puts it back."""
    try:
        yield
    finally:
        name, override = row["name"], row["source"] == "override"
        body = {"name": name, "value": row["value"]} if override else {"name": name, "clear": True}
        try:
            server.post("/v1/admin/settings.set", body)
        except httpx.HTTPError as e:
            undo = f"set {name} {row['value']}" if override else f"reset {name}"
            print(f"{name} was not put back ({e}); run: loom settings {undo}", file=sys.stderr)


def mint_arm_token(server: Server, org: str, namespace: str) -> tuple[str, str]:
    """(its name, a token) writer on `namespace` alone, which is its home: `loom_search`
    searches its token's home namespace. `org` names the owner's org on a server with auth
    off; with auth on the owner's token does."""
    name = f"{namespace}-search"
    body = {"org": org, "name": name, "namespaces": [namespace], "role": "writer"}
    reply = server.post("/v1/me/service_accounts.create", {**body, "ttl_days": ARM_TOKEN_TTL_DAYS})
    home = reply.get("saves_to")
    if home is not None and home != namespace:
        revoke(server, org, name)
        raise Stop(
            REFUSED,
            f"a token minted for {namespace} searches {home or 'no namespace'}, so "
            f"{SEARCH_TOOL} would not read the arm",
        )
    return name, str(reply["token"])


def revoke(server: Server, org: str, name: str) -> None:
    try:
        server.post("/v1/me/service_accounts.revoke", {"org": org, "name": name})
    except httpx.HTTPError as e:  # bookkeeping: the token expires within a day
        print(f"token {name} was not revoked ({e}); it expires within a day", file=sys.stderr)


# ---------------------------------------------------------------- one arm


@dataclass(frozen=True, slots=True)
class Arm:
    """What one arm measured: each query's scores by query id (never written out), the
    namespace's windows, the mean characters of the windows its searches returned, of a
    `loom_search` reply's text and of the windows a reply carries."""

    scores: Mapping[str, Mapping[str, float]]
    windows: int
    chars_per_window: float
    reply_chars: float
    hit_chars: float

    def mean(self, metric: str) -> float:
        return statistics.fmean(s[metric] for s in self.scores.values())

    def record(self) -> dict[str, Any]:
        return {
            "ndcg10": round(self.mean("ndcg@10"), 4),
            "recall10": round(self.mean("recall@10"), 4),
            "reply_chars": round(self.reply_chars, 1),
            "hit_chars": round(self.hit_chars, 1),
            "windows": self.windows,
            "chars_per_window": round(self.chars_per_window, 1),
        }


def windows_seen(post: SyncPost, seen: dict[tuple[str, int], int]) -> SyncPost:
    """`post`, keeping the length of each distinct window a `knowledge.search` returns."""

    def keeping(path: str, body: dict[str, Any]) -> Any:
        out = post(path, body)
        if path == "/v1/knowledge.search":
            for hit in out["results"]:
                seen[(hit["source_uri"], hit["chunk_idx"])] = len(hit["content"])
        return out

    return keeping


async def search_reply(
    session: Any,
    query: str,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """`loom_search`'s result for `query` at its default options, the call tried up to
    TOOL_ATTEMPTS times when it fails transiently: an HTTP 429 or 5xx, a dropped connection,
    a failed call, or a refusal that names a wait or says it may be retried."""
    from bench.agent_arms import McpError  # slow to import, and only a run reads it

    call = {"name": SEARCH_TOOL, "arguments": {"query": query}}
    for attempt in range(1, TOOL_ATTEMPTS + 1):
        last, wait = attempt == TOOL_ATTEMPTS, float(2**attempt)
        try:
            result = await session.rpc("tools/call", call)
        except httpx.HTTPStatusError as e:
            if last or (e.response.status_code != 429 and e.response.status_code < 500):
                raise
        except (httpx.TransportError, McpError):
            if last:
                raise
        else:
            if not result.get("isError"):
                return dict(result)
            body = result.get("structuredContent") or {}
            if last or not ("retry_after_s" in body or body.get("retryable")):
                raise SystemExit(f"{SEARCH_TOOL} answered {body.get('code') or 'an error'}")
            wait = float(body.get("retry_after_s") or wait)
        await sleep(wait)
    raise AssertionError("the last attempt returns or raises")


def hit_chars(result: Mapping[str, Any]) -> int:
    """The characters of the windows a `loom_search` result's knowledge hits carry."""
    knowledge = (result.get("structuredContent") or {}).get("knowledge") or {}
    return sum(len(h.get("content") or "") for h in knowledge.get("results") or [])


async def replies(
    server: Server, org: str, namespace: str, queries: Sequence[str]
) -> tuple[float, float]:
    """The mean characters of the text `loom_search` answers each query with and of the
    windows its answer carries, over MCP under a token whose home is `namespace`."""
    from bench.agent_arms import McpSession  # slow to import, and only a run reads it

    name, token = mint_arm_token(server, org, namespace)
    text = hits = 0
    try:
        async with httpx.AsyncClient() as client:
            session = McpSession(client, server.base_url, token, name=AGENT)
            await session.open()
            try:
                for query in queries:
                    result = await search_reply(session, query)
                    blocks = result.get("content") or []
                    text += sum(len(b.get("text") or "") for b in blocks if b.get("type") == "text")
                    hits += hit_chars(result)
            finally:
                await session.close()
    finally:
        revoke(server, org, name)
    return text / len(queries), hits / len(queries)


# ---------------------------------------------------------------- gates and defaults


def gate_record(result: GateResult | WithheldResult) -> dict[str, Any]:
    if isinstance(result, WithheldResult):
        return {"verdict": result.verdict, "reason": result.reason}
    return {
        "verdict": result.verdict,
        "delta_pp": result.delta_pp,
        "lb_pp": result.lb_pp,
        "ub_pp": result.ub_pp,
    }


def gates(today: Arm, arm: Arm, band_pp: float) -> dict[str, dict[str, Any]]:
    """The size's non-inferiority gates against `today` on nDCG@10 and recall@10."""
    clusters = {q: q for q in today.scores}
    return {
        key: gate_record(
            paired_score_gate(
                {q: [s[metric]] for q, s in today.scores.items()},
                {q: [s[metric]] for q, s in arm.scores.items()},
                clusters=clusters,
                band_pp=band_pp,
                min_delta_pp=MARGIN_PP,
                confirm_few_clusters=FEW_CLUSTERS,
            )
        )
        for key, metric in GATED
    }


def size_verdict(gate: Mapping[str, Mapping[str, Any]]) -> Verdict:
    """`pass` when both gates pass, `fail` when either fails, else what is left."""
    verdicts = {gate[key]["verdict"] for key, _ in GATED}
    if verdicts == {"pass"}:
        return "pass"
    if "fail" in verdicts:
        return "fail"
    return "withheld" if "withheld" in verdicts else "unresolved"


def choose(sized: Mapping[int, Mapping[str, Any]], current: int) -> tuple[int, Verdict, str]:
    """The class's default, verdict and why, from its size records: the passing size with
    the best nDCG@10, the smaller on a tie; with none passing, `current`, and `fail` when
    every size failed a gate."""
    verdicts = {size: size_verdict(r["gate"]) for size, r in sized.items()}
    passing = [size for size, v in verdicts.items() if v == "pass"]
    if passing:
        best = max(passing, key=lambda size: (sized[size]["ndcg10"], -size))
        return best, "pass", f"{best} has the best nDCG@10 of the passing sizes"
    if not sized:
        return current, "withheld", "every size is past the candidate embedder's bound"
    verdict: Verdict = "fail" if set(verdicts.values()) == {"fail"} else "unresolved"
    return current, verdict, f"no size passed: the default stays {current}"


def class_record(
    s: ClassSet, today: Arm | None, sized: Mapping[int, Arm], current: int, band_pp: float
) -> dict[str, Any]:
    """One class's record: its counts, every arm with each size's gates, and the default
    and verdict they give; withheld, with the catalog's default, under MIN_CLASS_QUERIES."""
    record: dict[str, Any] = {
        "n_docs": len(s.docs),
        "n_queries": len(s.queries),
        "catalog_default": current,
    }
    if today is None or len(s.queries) < MIN_CLASS_QUERIES:
        return {
            **record,
            "arms": {},
            "default": current,
            "verdict": "withheld",
            "reason": f"n < {MIN_CLASS_QUERIES}",
        }
    arms = {size: {**a.record(), "gate": gates(today, a, band_pp)} for size, a in sized.items()}
    default, verdict, reason = choose(arms, current)
    return {
        **record,
        "arms": {TODAY: today.record(), **{str(size): r for size, r in arms.items()}},
        "default": default,
        "verdict": verdict,
        "reason": reason,
    }


def reply_ratio(
    classes: Mapping[str, Mapping[str, Any]], key: str = "reply_chars"
) -> tuple[float | None, list[str]]:
    """Characters per `loom_search` reply (`key`: of its text, or `hit_chars`, of the
    windows it carries) at each class's default over those at `today`, weighted by the
    class's queries, and the classes it covers: those measured at their default. None when
    it covers none."""
    chosen = today = 0.0
    covered = []
    for c, rec in classes.items():
        arm, base = rec["arms"].get(str(rec["default"])), rec["arms"].get(TODAY)
        if arm is not None and base is not None:
            chosen += arm[key] * rec["n_queries"]
            today += base[key] * rec["n_queries"]
            covered.append(c)
    return (chosen / today if today else None), covered


def check_replies(ratio: float | None) -> None:
    if ratio is not None and ratio > REPLY_GROWTH_MAX:
        raise Stop(
            REPLIES_GROW,
            f"replies grow {100 * (ratio - 1):.1f}%: above the "
            f"{100 * (REPLY_GROWTH_MAX - 1):.0f}% bound",
        )


def stride_chars(classes: Mapping[str, Mapping[str, Any]], share: float) -> dict[str, int]:
    """Characters per window step at each class's default measured: its mean characters
    per window times the stride share."""
    out = {}
    for c, rec in classes.items():
        if (arm := rec["arms"].get(str(rec["default"]))) is not None:
            out[c] = round(arm["chars_per_window"] * share)
    return out


# ---------------------------------------------------------------- the run


@dataclass
class Run:
    """One run: its two servers, its sizes and gate band, how long a setting takes to reach
    every candidate process (`spread_seconds`), and the candidate's bound once a refusal
    names it."""

    candidate: Server
    baseline: Server
    org: str
    sizes: Sequence[int]
    band_pp: float
    model: str
    spread_s: float
    run_id: str = field(default_factory=lambda: secrets.token_hex(4))
    # The candidate's window bound, once a refusal named it, and the sizes past it.
    bound: int | None = None
    dropped: list[int] = field(default_factory=list)

    def arm(self, server: Server, cls: ContentClass, arm: str, s: ClassSet) -> Arm:
        """Ingest the class's documents into a fresh namespace, score its queries and
        measure its replies; the namespace is erased when the arm ends, however it ends."""
        ns = f"bench-wc-{self.run_id}-{cls}-{arm}"
        tag = corpus_tag(s.docs, self.model)
        seen: dict[tuple[str, int], int] = {}
        with erase_on_exit_sync(server.post, org=self.org):
            ingest(server.post, self.org, ns, s.docs, tag, keep=False)
            windows = check_corpus(server.post, self.org, ns, s.docs, tag)
            post = windows_seen(server.post, seen)
            report = search(post, self.org, ns, s.queries, s.qrels, params={})
            text, hits = asyncio.run(replies(server, self.org, ns, list(s.queries.values())))
        scores = {row["id"]: row["metrics"] for row in report["queries"]}
        per_window = statistics.fmean(seen.values()) if seen else 0.0
        measured = Arm(scores, windows, per_window, text, hits)
        print(
            f"{cls} {arm}: n={len(scores)} nDCG@10 {measured.mean('ndcg@10'):.4f} recall@10 "
            f"{measured.mean('recall@10'):.4f} reply characters {text:.0f}",
            file=sys.stderr,
        )
        return measured

    def sized(self, cls: ContentClass, s: ClassSet, names: Sequence[str]) -> dict[int, Arm]:
        """One arm per size within the candidate's bound, with the window settings `names`
        at that size; a size past the bound is dropped."""
        arms: dict[int, Arm] = {}
        for size in self.sizes:
            if self.bound is None or size <= self.bound:
                bound = set_windows(self.candidate, names, size, self.spread_s)
                if bound is None:
                    arms[size] = self.arm(self.candidate, cls, str(size), s)
                    continue
                self.bound = bound
            if size not in self.dropped:
                self.dropped.append(size)
        return arms

    def measure(
        self, cls: ContentClass, s: ClassSet, rows: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, Any]:
        """The class's record, each window setting its arms set put back as `rows` has it
        when they end; no arm runs for a class with fewer than MIN_CLASS_QUERIES queries."""
        current = int(rows[setting_name(cls)]["default"])
        if len(s.queries) < MIN_CLASS_QUERIES:
            return class_record(s, None, {}, current, self.band_pp)
        today = self.arm(self.baseline, cls, TODAY, s)
        names = window_names(cls)
        with contextlib.ExitStack() as stack:
            for name in names:
                stack.enter_context(restored(self.candidate, rows[name]))
            sized = self.sized(cls, s, names)
        return class_record(s, today, sized, current, self.band_pp)

    def record(
        self,
        classes: Mapping[str, Mapping[str, Any]],
        candidate: Mapping[str, Any],
        baseline: Mapping[str, Any],
        share: float,
        labels: str,
    ) -> dict[str, Any]:
        """The run's record: figures only, no document, query or address; partial until
        every class is in."""
        ratio, covered = reply_ratio(classes)
        hits, _ = reply_ratio(classes, "hit_chars")
        return {
            "run_id": self.run_id,
            "partial": len(classes) < len(CLASSES),
            "embedder": self.model,
            "candidate": {k: candidate[k] for k in ("build_commit", "version")},
            "baseline_release": baseline["version"],
            "sizes": list(self.sizes),
            "bound": self.bound,
            "dropped": self.dropped,
            "margin_pp": MARGIN_PP,
            "classes": dict(classes),
            "reply_ratio": None if ratio is None else round(ratio, 4),
            "hit_ratio": None if hits is None else round(hits, 4),
            "reply_classes": covered,
            "stride_share": share,
            "stride_chars": stride_chars(classes, share),
            "labels": labels,
        }


def corpus_dirs(pairs: Sequence[tuple[ContentClass, Path]]) -> dict[ContentClass, Path]:
    """The `--corpus` directories by class; refused when two name one class, since a class
    reads one corpus."""
    dirs: dict[ContentClass, Path] = {}
    for label, root in pairs:
        if label in dirs:
            raise Stop(REFUSED, f"--corpus names {label} twice: give one corpus per class")
        dirs[label] = root
    return dirs


def run(args: argparse.Namespace) -> int:
    sets = class_sets(corpus_dirs(args.corpus), args.replay)
    labels = replay_labels(args.replay)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client() as client:
        candidate = Server(client, args.base_url, os.environ.get(args.token_env, ""))
        baseline = Server(client, args.baseline_url, os.environ.get(args.baseline_token_env, ""))
        cand, base = candidate.instrument(), baseline.instrument()
        model = same_embedder(cand, base)
        rows = window_rows(candidate, baseline)
        sizes = sorted(set(args.sizes))
        r = Run(
            candidate, baseline, args.org, sizes, args.gate_band, model, spread_seconds(candidate)
        )
        share = float(rows[STRIDE_SHARE]["value"])
        classes: dict[str, dict[str, Any]] = {}
        for c in CLASSES:
            classes[c] = r.measure(c, sets[c], rows)
            # Written after each class, so a run that stops keeps the classes it finished.
            record = r.record(classes, cand, base, share, labels)
            args.out.write_text(json.dumps(record, indent=1) + "\n")
    print("\n".join(render(record)))
    check_replies(record["reply_ratio"])
    return 0


# ---------------------------------------------------------------- the report


def _cell(arm: Mapping[str, Any] | None) -> str:
    """nDCG@10 / recall@10, and the size's verdict for a size arm; — for no arm."""
    if arm is None:
        return "—"
    cell = f"{arm['ndcg10']:.3f} / {arm['recall10']:.3f}"
    return f"{cell} {size_verdict(arm['gate'])}" if "gate" in arm else cell


def render(record: Mapping[str, Any]) -> list[str]:
    """The record as a Markdown table, one row a class, then the reply ratio, the
    characters per window step and the catalog defaults that move."""
    sizes = record["sizes"]
    head = ["Class", "Documents", "Queries", "Character windows"]
    head += [*(f"{s} tokens" for s in sizes), "Default", "Verdict"]
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    for c, rec in record["classes"].items():
        arms = rec["arms"]
        cells = [c, f"{rec['n_docs']:,}", f"{rec['n_queries']:,}", _cell(arms.get(TODAY))]
        cells += [_cell(arms.get(str(s))) for s in sizes]
        lines.append("| " + " | ".join([*cells, str(rec["default"]), rec["verdict"]]) + " |")
    lines.append("")
    if record["partial"]:
        lines.append(f"Partial: {len(record['classes'])} of {len(CLASSES)} classes measured")
    if record["dropped"]:
        dropped = ", ".join(map(str, record["dropped"]))
        lines.append(f"Past the candidate embedder's bound of {record['bound']} tokens: {dropped}")
    ratio, hits = record["reply_ratio"], record["hit_ratio"]
    if ratio is None:
        lines.append("Replies: no class was measured at its default")
    else:
        lines.append(
            f"Replies at the defaults: {ratio:.3f} x those at the character windows "
            f"({', '.join(record['reply_classes'])}); the windows they carry: "
            + ("none at the character windows" if hits is None else f"{hits:.3f} x")
        )
    steps = ", ".join(f"{c} {n:,}" for c, n in record["stride_chars"].items())
    lines.append(f"Characters per window step at the defaults: {steps or '—'}")
    lines += [
        f"{setting_name(c)}: {rec['catalog_default']} -> {rec['default']}"
        for c, rec in record["classes"].items()
        if rec["default"] != rec["catalog_default"]
    ]
    return lines


def report(args: argparse.Namespace) -> int:
    print("\n".join(render(json.loads(args.record.read_text()))))
    return 0


# ---------------------------------------------------------------- the replay set


def parity_recording() -> ModuleType:
    try:
        from loom.parity import recording
    except ModuleNotFoundError:  # a checkout without the SDK installed
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom.parity import recording
    return recording


def placements(
    recording: Any, id_map: Any, judged: Mapping[str, Mapping[str, int]] | None
) -> dict[str, list[str]]:
    """Each mapped baseline id the recording ranks (and exists) or `judged` names, with
    the namespaces its address is read in: the map's, else those of the queries that
    name it, in order."""
    out: dict[str, list[str]] = {}
    for q in recording.queries:
        named = [h.id for h in q.ranked if h.exists is not False]
        for bid in [*named, *(judged or {}).get(q.query_id, {})]:
            entry = id_map.entries.get(bid)
            if entry is None or entry.state != "mapped":
                continue
            places = (entry.namespace,) if entry.namespace else q.namespaces
            out[bid] = list(dict.fromkeys([*out.get(bid, ()), *places]))
    return out


def read_document(server: Server, org: str, namespace: str, address: str) -> dict[str, Any] | None:
    """The document at `address` as a corpus row, with the metadata of its discussion
    kind alone; None when the token reads nothing there."""
    body = {"org": org, "namespace": namespace, "source_uri": address}
    try:
        answer = server.post("/v1/knowledge.get", body)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (403, 404):
            return None
        raise
    if not answer.get("found"):
        return None
    row: dict[str, Any] = {
        "_id": address,
        "title": answer.get("title") or "",
        "text": answer.get("content") or "",
    }
    if kind := discussion_kind(answer.get("metadata") or {}):
        row["metadata"] = dict(DISCUSSION_METADATA[kind])
    return row


def replay_judgements(
    recording: Any, judged: Mapping[str, Mapping[str, int]] | None, addresses: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, dict[str, int]]]:
    """Each query and its judgements of the exported documents, by address: `judged`'s
    grades when given, else grade 1 for each of its recorded top 10 that exists. A query
    with no relevant document left is dropped."""
    queries: dict[str, str] = {}
    qrels: dict[str, dict[str, int]] = {}
    for q in recording.queries:
        if judged is None:
            grades = {h.id: 1 for h in q.ranked[:10] if h.exists is not False}
        else:
            grades = dict(judged.get(q.query_id, {}))
        by_address: dict[str, int] = {}
        for bid, grade in grades.items():
            if (address := addresses.get(bid)) is not None:
                by_address[address] = max(grade, by_address.get(address, grade))
        if any(g > 0 for g in by_address.values()):
            queries[q.query_id] = q.query
            qrels[q.query_id] = by_address
    return queries, qrels


def write_beir(
    out: Path,
    docs: Sequence[Mapping[str, Any]],
    queries: Mapping[str, str],
    qrels: Mapping[str, Mapping[str, int]],
) -> None:
    (out / "qrels").mkdir(parents=True, exist_ok=True)
    with (out / "corpus.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(d) + "\n" for d in docs)
    with (out / "queries.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps({"_id": q, "text": t}) + "\n" for q, t in queries.items())
    lines = [f"{q}\t{d}\t{g}\n" for q, judged in qrels.items() for d, g in judged.items()]
    (out / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\n" + "".join(lines))


def export_replay(args: argparse.Namespace) -> int:
    """Write the replay set: the documents a parity recording ranks or `--qrels` judges,
    read through `knowledge.get`, its queries, and their judgements, in BEIR form, with a
    manifest of counts and input hashes. Refused inside the repository."""
    out = args.out.resolve()
    if out.is_relative_to(ROOT):
        raise Stop(
            REFUSED, "the replay set holds private documents: write it outside the repository"
        )
    parity = parity_recording()
    try:
        recording = parity.read_recording(args.recording)
        id_map = parity.read_id_map(args.id_map)
    except parity.RecordingError as e:
        raise Stop(REFUSED, str(e)) from e
    judged = read_qrels(args.qrels) if args.qrels else None
    wanted = placements(recording, id_map, judged)
    docs: dict[str, dict[str, Any]] = {}
    addresses: dict[str, str] = {}
    with httpx.Client() as client:
        server = Server(client, args.base_url, os.environ.get(args.token_env, ""))
        for bid, namespaces in wanted.items():
            address = id_map.entries[bid].address
            if address not in docs:
                rows = (read_document(server, args.org, ns, address) for ns in namespaces)
                if (row := next((r for r in rows if r is not None), None)) is None:
                    continue
                docs[address] = row
            addresses[bid] = address
    queries, qrels = replay_judgements(recording, judged, addresses)
    write_beir(out, list(docs.values()), queries, qrels)
    manifest = {
        "labels": "baseline_top10" if judged is None else "qrels",
        "recording_sha256": recording.sha256,
        "id_map_sha256": id_map.sha256,
        "documents": len(docs),
        "queries": len(queries),
        "unread": len(wanted) - len(addresses),
    }
    (out / MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n")
    print(json.dumps(manifest), file=sys.stderr)
    return 0


# ---------------------------------------------------------------- the command line


def corpus_arg(value: str) -> tuple[ContentClass, Path]:
    """`CLASS=DIR` as (class, directory)."""
    label, _, root = value.partition("=")
    if label not in CLASSES or not root:
        raise argparse.ArgumentTypeError(f"takes CLASS=DIR, CLASS one of {', '.join(CLASSES)}")
    return cast(ContentClass, label), Path(root)


def sizes_arg(value: str) -> list[int]:
    try:
        sizes = [int(s) for s in value.split(",") if s.strip()]
    except ValueError as e:
        raise argparse.ArgumentTypeError("takes comma-separated token counts") from e
    if not sizes or min(sizes) < 1:
        raise argparse.ArgumentTypeError("takes comma-separated token counts")
    return sizes


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(required=True)
    base_url = os.environ.get("LOOM_BASE_URL", "http://localhost:7777")

    ex = sub.add_parser("export-replay", help="write the replay set from a parity recording")
    ex.add_argument("--recording", type=Path, required=True, help="the recording (JSONL)")
    ex.add_argument("--id-map", type=Path, required=True, help="its id map (CSV)")
    ex.add_argument(
        "--qrels",
        type=Path,
        help="graded judgements (BEIR qrels over query and baseline ids); default: each "
        "query's recorded top 10 at grade 1",
    )
    ex.add_argument("--base-url", default=base_url, help="the deployment the documents are in")
    ex.add_argument("--token-env", default="LOOM_API_KEY", help="the variable holding its token")
    ex.add_argument("--org", required=True)
    ex.add_argument("--out", type=Path, required=True, help="a directory outside the repository")
    ex.set_defaults(command=export_replay)

    r = sub.add_parser("run", help="measure every class's sizes against the character windows")
    r.add_argument("--base-url", default=base_url, help="the candidate server")
    r.add_argument("--token-env", default="LOOM_API_KEY", help="the variable holding its token")
    r.add_argument("--baseline-url", required=True, help="the release before token windows")
    r.add_argument(
        "--baseline-token-env",
        default="LOOM_BASELINE_API_KEY",
        help="the variable holding the baseline server's token",
    )
    r.add_argument("--org", default="bench")
    r.add_argument(
        "--corpus",
        type=corpus_arg,
        action="append",
        default=[],
        metavar="CLASS=DIR",
        help="a public corpus of one class, once per class",
    )
    r.add_argument("--replay", type=Path, help="the directory export-replay wrote")
    r.add_argument(
        "--sizes",
        type=sizes_arg,
        default=list(CANDIDATE_TOKENS),
        help=f"window sizes in tokens (default {','.join(map(str, CANDIDATE_TOKENS))})",
    )
    # Not `add_gate_arguments`: its margin, calibration and failure-limit flags have nothing
    # to act on here, since the margin is MARGIN_PP and every query has its scores.
    r.add_argument(
        "--gate-band",
        type=float,
        default=DEFAULT_BAND_PP,
        help=f"the measured null band in points, for an unresolved gate's reason (default "
        f"{DEFAULT_BAND_PP})",
    )
    r.add_argument("--out", type=Path, default=ROOT / "bench" / "out" / "window_classes.json")
    r.set_defaults(command=run)

    rep = sub.add_parser("report", help="print a run's record as the results table")
    rep.add_argument("record", type=Path)
    rep.set_defaults(command=report)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.command(args))
    except Stop as e:
        print(e, file=sys.stderr)
        return e.code


if __name__ == "__main__":
    raise SystemExit(main())
