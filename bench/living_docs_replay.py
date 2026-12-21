"""The history replay: trunk history through the real ingest and anchor worker, one fetch
unit at a time, and every mark part each unit opened and closed (the release gate's flag
precision is labelled on them).

For each repository (`--repo NAME=URL[#TRUNK]`, at least three: a monorepo, a library and
a service; the URLs are arguments, never committed), on the private ClickHouse the env
file names (`loom-dev-setup`):

    prepare   a bare clone of URL at `<work>/<host>/<owner>/<name>.git`, and the units of
              the last --days of first-parent trunk history up to --until: a merge commit,
              a squash commit (a subject ending `(#N)`), a rebase-merged pull request
              (commits GitHub committed at one time) or a pushed series (direct commits
              with one committer and one commit time) is one unit.
    baseline  the repository configured in LOOM_CODE_REPOS_JSON with that clone as its
              remote; the clone's trunk set to the first unit's parent; `loom code init` and
              `loom code backfill --commit` there; repository documents on
              (`code.repo.set_documents`); then as for a unit.
    units     the clone's trunk moved to the unit's tip; `code.refresh` with `wait` until
              the index and the documents leg are at the tip; the anchor worker's reconcile
              and follow passes until the trunk is checked at the tip and neither pass finds
              work or fails; then the open parts of the repository's marks compared with the
              unit before.

The remote is the clone's path relative to --work, `<host>/<owner>/<name>.git`, which the
replay runs in: the mirror fetches it as it fetches any remote, and the repository's id is
the id of URL, so a document's `loom-repo: <host>/<owner>/<name>` resolves to it.

Writes to --out, appending one unit at a time:

    marks.jsonl       a row per mark part opened (`event: opened`) or closed (`closed`)
    suppressed.jsonl  a row per change a quiet rule advanced without a `changed` part:
                      `doc_only` (only a docstring changed), `member_only` (the container
                      decision: only members its section does not cite changed),
                      `companion` (a frontmatter file anchor's section row left fresh for
                      a state other than `changed`, which its document row raises)
    per_unit.csv      a row per unit: the marks it opened (one per section, as Loom counts
                      them), those with a part of each channel, and the parts it opened
                      and closed
    corpus.jsonl      at the end: each replayed document that holds a live anchor, its
                      headings and the symbol names its anchors name (the top-3 replay's
                      corpus queries)
    repos.json        the replayed repositories' LOOM_CODE_REPOS_JSON, which the top-3
                      replay serves marks with
    state.json        progress: a killed run continues at the unit it was in
    suppressed.<repository>.<i>.jsonl
                      the quiet-rule changes of the unit in progress, as they are made: a
                      killed unit keeps them, since its restart does not advance them again

A mark part is one anchor's reason on a section's mark; it is what a person labels
(`living_docs_label.py`). Running it calls no provider with the fake embedder and LLM in
the env file, but indexes for hours, so it runs only on request (`bench` rule):

    export PYTHONPATH=$PWD
    .venv/bin/python bench/living_docs_replay.py --env-file $PWD/.env --out out \\
        --work work --repo mono=<url> --repo lib=<url> --repo svc=<url>
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from itertools import groupby
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.code_dependents_replay import load_env  # noqa: E402
from bench.living_docs_label import CHANNELS, read_jsonl, unit_summary, write_jsonl  # noqa: E402

DAYS = 90
PASSES_MAX = 50  # code.refresh calls a unit may take before the replay stops on it
ROUNDS_MAX = 10  # anchor worker rounds a unit may take before the replay stops on it
WAIT_S = 900  # code.refresh's longest wait
CORPUS_PAGE = 200
OUTPUTS = ("marks.jsonl", "suppressed.jsonl", "per_unit.csv")
UNIT_COLUMNS = (
    "repository",
    "unit",
    "tip",
    "kind",
    "commits",
    "marks",
    *CHANNELS,
    "parts",
    "closed",
)
# the anchor worker's counts that mean a pass found work, or left some: the next pass tries
# again what one failed on
PASS_WORK_COUNTS = (
    "raised",
    "advanced",
    "returned",
    "baselined",
    "resolved",
    "reparsed",
    "gone",
    "busy",
    "errors",
)
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_PR_SUFFIX = re.compile(r"\(#(\d+)\)\s*$")
_PR_MERGE = re.compile(r"Merge pull request #(\d+)")
_GITHUB = re.compile(r"github\.com[:/]([^/]+)/([^/]+)")
GITHUB_COMMITTER = "noreply@github.com"  # the committer of each commit GitHub's merge makes
SERIES = frozenset({"rebase", "push"})  # the kinds whose commits of one time are one unit


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple[str, ...]
    time: int
    email: str
    subject: str

    @property
    def pull_request(self) -> str:
        """`#N` for a pull request's merge or squash commit, else ''."""
        merge = len(self.parents) > 1
        m = _PR_MERGE.match(self.subject) if merge else _PR_SUFFIX.search(self.subject)
        return f"#{m.group(1)}" if m else ""

    @property
    def kind(self) -> str:
        if len(self.parents) > 1:
            return "merge"
        if self.pull_request:
            return "squash"
        # a rebase merge's commits carry no `(#N)`: GitHub's committer marks them
        return "rebase" if self.email == GITHUB_COMMITTER else "push"


@dataclass(frozen=True)
class Unit:
    """One fetch: trunk moves from `base` to `tip`."""

    tip: str
    base: str
    kind: str  # merge | squash | rebase | push
    commits: int
    pull_request: str

    @property
    def name(self) -> str:
        return self.pull_request or self.tip[:12]


def _series(c: Commit) -> tuple[Any, ...]:
    """What consecutive commits of one unit share: a merge or squash commit is a unit of its
    own; commits with one committer and one commit time were rebase-merged or pushed
    together."""
    return (c.kind, c.email, c.time) if c.kind in SERIES else (c.sha,)


def plan_units(commits: Sequence[Commit]) -> list[Unit]:
    """The fetch units of first-parent `commits`, oldest first (a root commit has no
    parent to start from, so none begins with it)."""
    units = []
    for _, group in groupby((c for c in commits if c.parents), key=_series):
        run = list(group)
        first = run[0]
        units.append(Unit(run[-1].sha, first.parents[0], first.kind, len(run), first.pull_request))
    return units


def git(git_dir: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "--git-dir", str(git_dir), *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def history(source: Path, tip: str, days: int) -> list[Commit]:
    """The first-parent commits of the `days` before `tip`'s commit time, oldest first."""
    end = int(git(source, "show", "-s", "--format=%ct", tip))
    log = git(
        source,
        "log",
        "--first-parent",
        "--reverse",
        f"--since=@{end - days * 86_400}",
        "--format=%H%x1f%P%x1f%ct%x1f%ce%x1f%s",
        tip,
    )
    rows = [line.split("\x1f", 4) for line in log.splitlines() if line]
    return [Commit(sha, tuple(p.split()), int(ct), email, subj) for sha, p, ct, email, subj in rows]


@dataclass(frozen=True)
class Spec:
    name: str
    url: str
    trunk: str  # '' = the remote's default branch

    @property
    def namespace(self) -> str:
        return f"code-{self.name}"


def parse_repo(text: str) -> Spec:
    name, sep, rest = text.partition("=")
    url, _, trunk = rest.partition("#")
    if not sep or not url or not _NAME.fullmatch(name):
        raise argparse.ArgumentTypeError(
            "--repo is NAME=URL[#TRUNK]; NAME is lower-case letters, digits and -"
        )
    return Spec(name, url, trunk)


def remote_of(url: str) -> str:
    """The clone's path under --work, `<host>/<owner>/<name>.git`: a local remote whose
    repository id is URL's."""
    from server.code.domain.index.remote import written_ref

    ref = written_ref(url)
    if ref.count("/") != 2:
        raise SystemExit(f"{url}: a remote URL names a host, an owner and a name")
    return f"{ref}.git"


def repo_of(url: str) -> str:
    """The `repo` of URL's entry: the `<owner>/<name>` of its clone's path."""
    return remote_of(url).removesuffix(".git").split("/", 1)[1]


def diff_fields(url: str, base: str, tip: str) -> dict[str, str]:
    """Where a labeller reads a unit's changes from `base` to `tip`: `diff_url`, their
    GitHub page ('' on another host), and `revs`, what `git diff` takes in the clone. A
    merge's unit starts at its first parent, so this is what the merge brought in, not its
    combined diff (empty for a clean merge)."""
    m = _GITHUB.search(url.removesuffix(".git"))
    page = f"https://github.com/{m.group(1)}/{m.group(2)}" if m else ""
    return {"diff_url": page and f"{page}/compare/{base}...{tip}", "revs": f"{base}..{tip}"}


def prepare(spec: Spec, work: Path, days: int, until: str) -> dict[str, Any]:
    """Clone the repository and plan its units: its state entry."""
    source = work / remote_of(spec.url)
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--bare", "--quiet", spec.url, str(source)], check=True)
    trunk = spec.trunk or git(source, "symbolic-ref", "--short", "HEAD").strip()
    tip = git(source, "rev-parse", f"{until or 'refs/heads/' + trunk}^{{commit}}").strip()
    # kept reachable once the trunk is moved back
    git(source, "update-ref", "refs/replay/until", tip)
    units = plan_units(history(source, tip, days))
    if not units:
        raise SystemExit(f"{spec.name}: no trunk commit in the {days} days before {tip[:12]}")
    return {"trunk": trunk, "units": [asdict(u) for u in units], "done": -1, "open": {}}


def repos_json(specs: Sequence[Spec], state: Mapping[str, Any], work: Path, org: str) -> str:
    """LOOM_CODE_REPOS_JSON for the replayed repositories."""
    return json.dumps(
        [
            {
                "org": org,
                "namespace": s.namespace,
                "repo": repo_of(s.url),
                "git_dir": str(work / "mirrors" / f"{s.name}.git"),
                "git_remote": remote_of(s.url),
                "git_branch": state["repos"][s.name]["trunk"],
                "org_readable": True,
                "git_fetch_pr_heads": False,
            }
            for s in specs
        ]
    )


def part_id(mark: Any, part: Mapping[str, Any]) -> str:
    """A part's id in the replay: its episode, then its channel, declaration and opening
    time, which a relocated section's re-keying keeps (its anchor key does not)."""
    seed = "\x00".join((part["channel"], part["declared"], part["opened_at"]))
    return f"{mark.mark_id}/{hashlib.sha256(seed.encode()).hexdigest()[:10]}"


def episode_of(pid: str) -> str:
    """The mark id a part id begins with."""
    return pid.partition("/")[0]


def section_text(path: Sequence[str]) -> str:
    """A section as a labeller finds it: its heading path, or `(document)` at the top."""
    return " › ".join(path) or "(document)"


def part_row(
    event: str, repository: str, unit: Unit, url: str, mark: Any, part: Any
) -> dict[str, Any]:
    """A marks.jsonl row. `change_kind` is the part's signature or body for a `changed`
    part, else its state (moved, missing, unresolved). `diff_url` and `revs` span the whole
    unit: `commit` is the newest of its commits that changed the part's file, which in a
    series of several need not be the one that changed the symbol."""
    from server.knowledge.domain.marks import closer_of

    row = {
        "event": event,
        "mark_id": part_id(mark, part),
        "repository": repository,
        "unit": unit.name,
        "namespace": mark.namespace,
        "document": mark.source_uri,
        "section": section_text(mark.section_path),
        "section_key": mark.section_key,
        "anchor": part["declared"],
        "kind": part["kind"],
        "channel": part["channel"],
        "state": part["state"],
        "change_kind": part["change_kind"] if part["state"] == "changed" else part["state"],
        "def_kind": part["def_kind"],
        "commit": part["first_commit"],
        **diff_fields(url, unit.base, unit.tip),
        "opened_at": part["opened_at"],
    }
    if event == "closed":
        row |= {
            "how": part["how"],
            "closer": closer_of(part["by"]),
            "by_channel": part["by_channel"],
            "format_only": part["format_only"],
        }
    return row


async def open_parts(org: str, repo_id: str) -> dict[str, tuple[Any, Any]]:
    """part id -> (mark, part) for each open part of the repository's open marks, read a
    page of documents at a time."""
    from server.knowledge.domain import marks
    from server.knowledge.store import document_marks

    out: dict[str, tuple[Any, Any]] = {}
    async for docs in document_marks.open_key_pages(org, repo_id):
        found = await document_marks.open_of_documents(org, docs)
        out |= {
            part_id(m, p): (m, p)
            for of_doc in found.values()
            for m in of_doc
            for p in marks.open_parts(m)
            if p["repo_id"] == repo_id
        }
    return out


async def closed_parts(org: str, gone: Mapping[str, Sequence[str]]) -> list[tuple[Any, Any]]:
    """The (mark, part) of each part id in `gone` (part id -> [namespace, source_uri]), as
    the newest version of its episode holds it now; a part the episode no longer holds is
    left out."""
    from server.core.ch import get_client
    from server.knowledge.store.document_marks import EPISODES, mark_of

    by_doc: dict[tuple[str, str], list[str]] = defaultdict(list)
    for pid, (ns, uri) in gone.items():
        by_doc[(ns, uri)].append(pid)
    out = []
    for (ns, uri), pids in sorted(by_doc.items()):
        ids = sorted({episode_of(pid) for pid in pids})
        # a prefix of the episode key, one row per episode however many the document holds
        rows = await get_client().query_all(
            f"SELECT * FROM {EPISODES} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND source_uri = {uri:String}"
            " AND mark_id IN {ids:Array(UUID)} LIMIT {n:UInt32}",
            {"org": org, "ns": ns, "uri": uri, "ids": ids, "n": len(ids)},
        )
        held = {part_id(m, p): (m, p) for m in map(mark_of, rows) for p in m.parts}
        out += [held[pid] for pid in sorted(pids) if pid in held]
    return out


class Notes:
    """Where the quiet rules' notes go: the file of the unit in progress, none at a baseline.
    Each note is appended as it is made, so a killed unit's notes outlive it: the advances
    they record are committed, and its restart does not make them again."""

    def __init__(self) -> None:
        self.path: Path | None = None

    def add(self, row: Mapping[str, Any]) -> None:
        if self.path is not None:
            write_jsonl(self.path, [row], append=True)


@contextmanager
def quiet_rules_watched(notes: Notes) -> Iterator[None]:
    """The anchor engine with each change a quiet rule advances without a `changed` part
    added to `notes`: the rules themselves run unchanged."""
    from server.knowledge.app.anchor_subject import DocumentAnchors
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_rows import full_key, is_companion

    quiet, change = DocumentAnchors._quiet_change, DocumentAnchors.part_change

    def note(subject: Any, r: Any, path: str, name: str, rule: str) -> None:
        # the row's whole key: documents that declare one anchor share its anchor key
        seed = "\x00".join((*full_key(r), subject.head))
        digest = hashlib.sha256(seed.encode()).hexdigest()
        notes.add(
            {
                "change_id": digest[:16],
                "code_namespace": subject.cns,
                "commit": subject.head,
                "anchor": r["declared"],
                "namespace": r["namespace"],
                "document": r["source_uri"],
                "section": section_text(r["section_path"]),
                "section_key": r["section_key"],
                "path": path,
                "name": name,
                "rule": rule,
            }
        )

    async def quiet_change(self: Any, r: Any, link: Any) -> bool:
        doc_only = self.counts.doc_only
        kept = await quiet(self, r, link)
        if kept:
            rule = "doc_only" if self.counts.doc_only > doc_only else "member_only"
            note(self, r, link.path, link.qualified_name, rule)
        return kept

    def part_change(self: Any, r: Any, new: Any, ref: Any) -> Any:
        out = change(self, r, new, ref)
        if out is None and is_companion(r):
            alone = marks.raises(
                kind=r["kind"],
                tracks=bool(r["tracks"]),
                state=new["state"],
                muted=r["muted_at"] is not None,
                resolvable=bool(r["resolvable"]),
                companion=False,
            )
            if alone:
                note(self, r, new["path"], new["qualified_name"], "companion")
        return out

    with (
        mock.patch.object(DocumentAnchors, "_quiet_change", quiet_change),
        mock.patch.object(DocumentAnchors, "part_change", part_change),
    ):
        yield


def run_cli(work: Path, *args: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    subprocess.run([sys.executable, "-m", "server.cli", *args], check=True, cwd=work, env=env)


def idle(passes: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the anchor worker's passes found no work and failed on nothing: a unit is
    recorded only once its marks are all written."""
    return not any(p[k] for p in passes for k in PASS_WORK_COUNTS)


async def reach(org: str, ns: str, tip: str) -> None:
    """`code.refresh` with wait until the index and the documents leg are at `tip`, then the
    anchor worker until the trunk is checked at `tip` and its passes are idle."""
    from server.code.api.models_ingest import CodeRefreshInput
    from server.code.app.ingest import handle_code_refresh
    from server.code.domain.index import repo_documents
    from server.code.store.index import CodeRepo
    from server.knowledge.domain.anchor_check import CHECKED_MARK
    from server.knowledge.store import document_anchors
    from server.knowledge.workers import doc_anchors

    repo = CodeRepo()
    wanted = {"git_head": tip, repo_documents.HEAD_KEY: tip}
    for _ in range(PASSES_MAX):
        await handle_code_refresh(
            CodeRefreshInput(org=org, namespace=ns, wait=True, wait_timeout_seconds=WAIT_S)
        )
        if await repo.get_states(org, ns, list(wanted)) == wanted:
            break
    else:
        raise SystemExit(f"{ns}: the index did not reach {tip[:12]} in {PASSES_MAX} passes")
    for _ in range(ROUNDS_MAX):
        passes = [await doc_anchors.run_reconcile_pass(), await doc_anchors.run_pass()]
        checked = await repo.get_state(org, ns, CHECKED_MARK) == tip
        if idle(passes) and (checked or not await document_anchors.holds_live(org, ns)):
            return
    raise SystemExit(
        f"{ns}: the anchor worker was not idle at {tip[:12]} in {ROUNDS_MAX} rounds"
        " (its log names what a pass failed on)"
    )


async def baseline(spec: Spec, rs: dict[str, Any], org: str, work: Path) -> None:
    """The repository indexed with its documents and anchors at the first unit's parent."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.app.repo_admin import handle_code_repo_set_documents

    base = rs["units"][0]["base"]
    git(work / remote_of(spec.url), "update-ref", f"refs/heads/{rs['trunk']}", base)
    run_cli(work, "code", "init", "--org", org, "--namespace", spec.namespace)
    run_cli(work, "code", "backfill", "--org", org, "--namespace", spec.namespace, "--commit", base)
    await handle_code_repo_set_documents(
        CodeRepoSetDocumentsInput(org=org, namespace=spec.namespace, enabled=True)
    )
    await reach(org, spec.namespace, base)


def unit_row(
    repository: str, unit: Unit, rows: Sequence[Mapping[str, Any]], before: Collection[str]
) -> dict[str, Any]:
    """The unit's per_unit.csv row: `marks` the episodes it opened, one per section as Loom
    counts them (FR-9), each channel those of them with a part of that channel, and the
    parts it opened and closed. `before` holds the part ids open before the unit."""
    was_open = {episode_of(pid) for pid in before}
    opened = [r for r in rows if r["event"] == "opened"]
    new = {(m, r["channel"]) for r in opened if (m := episode_of(r["mark_id"])) not in was_open}
    channels = Counter(channel for _, channel in new)
    return {
        "repository": repository,
        "unit": unit.name,
        "tip": unit.tip,
        "kind": unit.kind,
        "commits": unit.commits,
        "marks": len({m for m, _ in new}),
        **{c: channels[c] for c in CHANNELS},
        "parts": len(opened),
        "closed": sum(1 for r in rows if r["event"] == "closed"),
    }


def append_unit(
    out: Path,
    marks: Sequence[Mapping[str, Any]],
    suppressed: Sequence[Mapping[str, Any]],
    unit: Mapping[str, Any],
) -> None:
    write_jsonl(out / "marks.jsonl", marks, append=True)
    write_jsonl(out / "suppressed.jsonl", suppressed, append=True)
    path = out / "per_unit.csv"
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=UNIT_COLUMNS)
        if new:
            writer.writeheader()
        writer.writerow(unit)


def cut_back(out: Path, sizes: Mapping[str, int]) -> None:
    """Each output as it was when the last unit finished: the unit a killed run was in is
    written again whole, its quiet-rule changes from the notes file a restart keeps."""
    for name in OUTPUTS:
        if (out / name).exists():
            os.truncate(out / name, sizes.get(name, 0))


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


def open_part_documents(now: Mapping[str, tuple[Any, Any]]) -> dict[str, list[str]]:
    """What state.json keeps of the open parts: part id -> [namespace, source_uri]."""
    return {pid: [m.namespace, m.source_uri] for pid, (m, _) in now.items()}


async def unit_rows(
    org: str,
    spec: Spec,
    unit: Unit,
    before: Mapping[str, Sequence[str]],
    now: Mapping[str, tuple[Any, Any]],
) -> list[dict[str, Any]]:
    """The parts `unit` opened, then the parts it closed, each in part id order."""
    gone = {pid: doc for pid, doc in before.items() if pid not in now}
    return [
        *(
            part_row("opened", spec.name, unit, spec.url, m, p)
            for pid, (m, p) in sorted(now.items())
            if pid not in before
        ),
        *(
            part_row("closed", spec.name, unit, spec.url, m, p)
            for m, p in await closed_parts(org, gone)
        ),
    ]


def suppressed_rows(
    spec: Spec, unit: Unit, notes: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The changes the quiet rules advanced in `unit`, each once, in change id order."""
    where = diff_fields(spec.url, unit.base, unit.tip)
    once = {s["change_id"]: {**s, "repository": spec.name, "unit": unit.name} for s in notes}
    return [once[k] | where for k in sorted(once)]


async def replay_repository(
    spec: Spec, state: dict[str, Any], org: str, work: Path, out: Path, notes: Notes
) -> None:
    """The repository's baseline, then each unit not done yet."""
    from server.code.domain.index.repo_documents import repo_id
    from server.core.ch import set_query_tag

    rs = state["repos"][spec.name]
    rid = repo_id(remote_of(spec.url), repo_of(spec.url))
    notes.path = None
    if rs["done"] < 0:
        set_query_tag(f"living-docs-replay {spec.name} baseline")
        await baseline(spec, rs, org, work)
        rs["open"], rs["done"] = open_part_documents(await open_parts(org, rid)), 0
        save_state(out / "state.json", state)
    units = [Unit(**u) for u in rs["units"]]
    for i in range(rs["done"], len(units)):
        unit = units[i]
        set_query_tag(f"living-docs-replay {spec.name} {unit.name}")
        git(work / remote_of(spec.url), "update-ref", f"refs/heads/{rs['trunk']}", unit.tip)
        notes.path = out / f"suppressed.{spec.name}.{i}.jsonl"
        await reach(org, spec.namespace, unit.tip)
        now = await open_parts(org, rid)
        rows = await unit_rows(org, spec, unit, rs["open"], now)
        noted = read_jsonl(notes.path) if notes.path.exists() else []
        append_unit(
            out,
            rows,
            suppressed_rows(spec, unit, noted),
            unit_row(spec.name, unit, rows, rs["open"]),
        )
        rs["open"], rs["done"] = open_part_documents(now), i + 1
        state["sizes"] = {name: (out / name).stat().st_size for name in OUTPUTS}
        save_state(out / "state.json", state)
        notes.path.unlink(missing_ok=True)
        print(f"{spec.name} {i + 1}/{len(units)} {unit.name}: {len(rows)} parts opened or closed")


async def corpus_rows(org: str, spec: Spec) -> list[dict[str, Any]]:
    """Each replayed document that holds a live anchor (one at the document level covers
    every section): its headings and the symbol names its anchors name."""
    from server.code.domain.index.repo_documents import repo_id
    from server.knowledge.store import document_anchors, document_parses

    rid = repo_id(remote_of(spec.url), repo_of(spec.url))
    rows: list[dict[str, Any]] = []
    after: tuple[str, str] | None = None
    while keys := await document_parses.scoped_page(org, rid, after, batch=CORPUS_PAGE):
        after = keys[-1]
        sections = await document_parses.sections_of_many(org, keys)
        anchors = await document_anchors.for_documents_many(
            org, keys, code_namespaces=[spec.namespace]
        )
        for ns, uri in keys:
            held = anchors.get((ns, uri), [])
            if not held:
                continue
            # a symbol's name without its module: `Invoice.total` of `billing::Invoice.total`
            names = {a["qualified_name"].rpartition("::")[2] for a in held if a["kind"] == "symbol"}
            rows.append(
                {
                    "repository": spec.name,
                    "namespace": ns,
                    "source_uri": uri,
                    "headings": [s.path[-1] for s in sections.get((ns, uri), []) if s.path],
                    "names": sorted(names - {"", "*"}),
                }
            )
    return rows


async def replay(specs: Sequence[Spec], state: dict[str, Any], args: argparse.Namespace) -> None:
    from server.core.ch import get_client, set_query_tag
    from server.wiring import wire

    wire()  # the insert stampers and observers the handlers' writes need
    await get_client().connect()
    notes = Notes()
    try:
        with quiet_rules_watched(notes):
            for spec in specs:
                await replay_repository(spec, state, args.org, args.work, args.out, notes)
        set_query_tag("living-docs-replay corpus")
        corpus = [row for spec in specs for row in await corpus_rows(args.org, spec)]
        write_jsonl(args.out / "corpus.jsonl", corpus)
    finally:
        await get_client().disconnect()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--repo", type=parse_repo, action="append", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True, help="clones and mirrors")
    ap.add_argument("--env-file", required=True, help="the private ClickHouse's .env")
    ap.add_argument("--org", default="living-docs-replay")
    ap.add_argument("--days", type=int, default=DAYS)
    ap.add_argument("--until", default="", help="the last commit replayed (default: trunk)")
    args = ap.parse_args(argv)
    specs: list[Spec] = args.repo
    if len(specs) < 3 or len({s.name for s in specs}) < len(specs):
        ap.error("--repo names at least three repositories, each NAME once")
    args.out, args.work = args.out.resolve(), args.work.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    load_env(str(Path(args.env_file).resolve()))
    path = args.out / "state.json"
    state = json.loads(path.read_text()) if path.exists() else {"repos": {}, "sizes": {}}
    for spec in specs:
        if spec.name not in state["repos"]:
            state["repos"][spec.name] = prepare(spec, args.work, args.days, args.until)
    save_state(path, state)
    cut_back(args.out, state["sizes"])
    os.environ["LOOM_CODE_REPOS_JSON"] = repos_json(specs, state, args.work, args.org)
    (args.out / "repos.json").write_text(os.environ["LOOM_CODE_REPOS_JSON"])
    # the remotes are paths relative to the work directory, for the CLI's runs too
    os.chdir(args.work)
    asyncio.run(replay(specs, state, args))
    with (args.out / "per_unit.csv").open(encoding="utf-8", newline="") as f:
        summary = unit_summary(csv.DictReader(f))
    print(json.dumps(summary, indent=2))
    for spec in specs:
        if spec.name not in summary:
            print(f"{spec.name}: no merged pull request in the replay", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
