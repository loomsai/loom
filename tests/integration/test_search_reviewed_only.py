"""`reviewed_only` against a real server. `memory.search` serves the rows a person other
than their writer attested, on the first page and on later ones, and a row whose review is
revoked is not served by any search that starts after the revoke returned. `search.query`
and `context.pack` serve those rows alone and name every section they did not run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

NS = "reviewed"
TOPIC = "The billing export runs nightly and writes one file per region"
# not a setting: how long the test waits for the search copy of a write or an attestation
SETTLE_S = 60.0


class _Space:
    """One org's namespace, a service account that writes and a person who reviews."""

    def __init__(self, base: str, mint: Any) -> None:
        self.base = base
        self.org = unique_org("reviewed-only")
        self.writer = mint(org=self.org, namespaces=[NS], subject="exporter")
        self.reviewer = mint(
            org=self.org, namespaces=[NS], subject="ada@loom.test", is_service_account=False
        )
        self.client = httpx.AsyncClient(timeout=180.0)

    async def call(self, op: str, token: str, *, tag: str = "", **body: Any) -> dict[str, Any]:
        """The answer to `op`; `tag` is the request id its statements carry in
        `system.query_log.log_comment`."""

        async def send() -> httpx.Response:
            return await self.client.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"}
                | ({"X-Request-Id": tag} if tag else {}),
            )

        answer = await past_rate_limit(send)
        assert answer.status_code == 200, (op, answer.status_code, answer.text[:300])
        return dict(answer.json())

    async def write(self, key: str, text: str) -> str:
        row = await self.call(
            "memory.set", self.writer, namespace=NS, agent="exporter", memory_key=key, value=text
        )
        return str(row["memory_id"])

    async def review(self, memory_id: str, *, revoke: bool = False, by: str = "") -> None:
        answer = await self.call(
            "memory.verify", by or self.reviewer, memory_id=memory_id, revoke=revoke
        )
        assert answer["found"] and answer["changed"], answer

    async def search(self, *, tag: str = "", **more: Any) -> dict[str, Any]:
        body = {
            "namespace": NS,
            "agent": "exporter",
            "query": TOPIC,
            "recipe": "fast",
            "auto_touch": False,
            "namespace_scope": "this",
            "reviewed_only": True,
            **more,
        }
        return await self.call("memory.search", self.writer, tag=tag, **body)

    async def served(self, want: set[str], **more: Any) -> dict[str, Any]:
        """The first filtered search that serves exactly `want`; fails after `SETTLE_S`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_S
        while True:
            out = await self.search(**more)
            keys = {h["memory_key"] for h in out["results"]}
            if keys == want:
                return out
            work = out.get("retrieval_work") or {}
            assert loop.time() < deadline, (
                f"served {sorted(keys)}, want {sorted(want)}; "
                f"dropped {work.get('review_filter_dropped')}, degraded {out.get('degraded')}"
            )
            await asyncio.sleep(0.2)


@pytest.fixture
async def space(control_plane_url: str, mint_test_token: Any) -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs the server's ClickHouse")
    space = _Space(control_plane_url, mint_test_token)
    yield space
    await space.client.aclose()


async def test_only_rows_another_person_attested_are_served_and_the_field_is_applied(
    space: _Space,
) -> None:
    """Fails when a row nobody attested, a row a service account attested or an edited
    row is served, when a reviewed row is missing, or when the server ignores the field."""
    ids = {
        key: await space.write(key, f"{TOPIC} ({key}).")
        for key in ("reviewed", "unattested", "by-a-pipeline", "edited")
    }
    await space.review(ids["reviewed"])
    await space.review(ids["edited"])
    await space.review(ids["by-a-pipeline"], by=space.writer)
    await space.call(
        "memory.set",
        space.writer,
        namespace=NS,
        agent="exporter",
        memory_key="edited",
        value=f"{TOPIC}, and one more for the totals.",
    )
    out = await space.served({"reviewed"})
    assert "reviewed_only" not in (out.get("ignored_args") or [])
    assert all(h["source"] == "fact" for h in out["results"])
    # The same search without the field serves all four rows.
    plain = await space.search(reviewed_only=False)
    assert {h["memory_key"] for h in plain["results"]} >= set(ids)


async def test_a_review_revoked_while_searches_run_is_never_served_after_it(
    space: _Space,
) -> None:
    """Twenty searches, later pages included, while one row's review is revoked. Fails
    when a call that began after the revoke returned serves the row, or when no call
    before the revoke served it."""
    keys = [f"export-{i}" for i in range(6)]
    ids = {key: await space.write(key, f"{TOPIC} (run {key}).") for key in keys}
    for memory_id in ids.values():
        await space.review(memory_id)
    await space.served(set(keys), top_k=10)
    target = keys[2]
    loop = asyncio.get_running_loop()
    calls: list[tuple[float, set[str]]] = []  # when each call began, and the keys it served

    async def walk() -> None:
        """One search and every later page of it. The tail is parked by an async insert,
        so a page read inside the flush window answers `page_expired` and is read again."""
        page = ""
        for _ in range(len(keys)):
            for _ in range(50):
                began = loop.time()
                out = await space.search(top_k=2, paging=True, **({"page": page} if page else {}))
                if not page or out.get("abstain_code") != "page_expired":
                    break
                await asyncio.sleep(0.1)
            calls.append((began, {h["memory_key"] for h in out["results"]}))
            page = out.get("next_page") or ""
            if not page:
                return

    before = [asyncio.create_task(walk()) for _ in range(10)]
    await space.review(ids[target], revoke=True)
    revoked = loop.time()
    after = [asyncio.create_task(walk()) for _ in range(10)]
    await asyncio.gather(*before, *after)

    assert len(calls) >= 20
    late = [served for began, served in calls if began > revoked]
    assert late and not any(target in served for served in late)
    # The other rows are still served, on first pages and on later ones.
    assert set().union(*late) == set(keys) - {target}


# not settings: the namespace's rows, of which one in a hundred is reviewed; the page
# asked for; and the searches measured, with the filter and without
ROWS = 1_000
PAGE = 10
SEARCHES = 5
# a search as a caller with no recipe sends it: every leg of the plan and the key-match arm
FULL = {"recipe": "", "search_mode": "bm25_hybrid", "top_k": PAGE}

_STATEMENTS = """
SELECT log_comment,
       has(tables, 'loom.memory_embeddings') AS leg,
       has(tables, 'loom.memory') AND position(query, 'verified_sha256') > 0
           AND position(query, 'PREWHERE (org, namespace, agent, user_id') > 0 AS heads,
       read_bytes, result_rows
FROM system.query_log
WHERE event_time > now() - INTERVAL 30 MINUTE AND type = 'QueryFinish'
  AND position(log_comment, {run:String}) > 0
"""


def _fact(key: str) -> str:
    """Words no other key's fact holds, so no row reads as another's restatement."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    return " ".join(digest[i : i + 8] for i in range(0, 48, 8))


def _statements(ch_client: Any, run: str) -> dict[str, list[tuple[bool, bool, int, int]]]:
    """The statements of the searches tagged with `run`, by the search's tag: whether
    each is a leg's read of the search copies or a keyed read of the heads, the bytes it
    read and the rows it returned."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    by_tag: dict[str, list[tuple[bool, bool, int, int]]] = {}
    for comment, leg, heads, read_bytes, result_rows in ch_client.query(
        _STATEMENTS, parameters={"run": run}
    ).result_rows:
        tag = next(word for word in str(comment).replace("=", " ").split() if run in word)
        by_tag.setdefault(tag, []).append(
            (bool(leg), bool(heads), int(read_bytes), int(result_rows))
        )
    return by_tag


async def test_one_reviewed_row_in_a_hundred_fills_the_page(space: _Space, ch_client: Any) -> None:
    """`ROWS` rows on one topic, one in a hundred reviewed by another person and as many
    attested by the service account that wrote them. Fails when a filtered page is not
    full of reviewed rows or names a degraded part, when the legs of the filtered searches
    read more bytes than those of the unfiltered ones, or when a filtered search reads the
    heads of its pool more than once or of more rows than the pool holds."""
    keys = [f"billing_export_region_{n:05d}" for n in range(ROWS)]
    reviewed = set(keys[::100])
    # Rows the legs' narrowing keeps and the check drops: the pool is larger than the page.
    by_a_pipeline = keys[50::100]
    for start in range(0, ROWS, 1000):
        # Each row states its own fact: a restatement of another row is not written.
        entries = [
            {"memory_key": key, "value": f"The billing export of {_fact(key)} runs nightly."}
            for key in keys[start : start + 1000]
        ]
        wrote = await space.call(
            "memory.bulk_set", space.writer, namespace=NS, agent="exporter", entries=entries
        )
        assert all(row["version"] for row in wrote["written"]), wrote["written"][:3]
    for key in sorted(reviewed):
        row = await space.call(
            "memory.get", space.writer, namespace=NS, agent="exporter", memory_key=key
        )
        await space.review(str(row["memory_id"]))
    for key in by_a_pipeline:
        row = await space.call(
            "memory.get", space.writer, namespace=NS, agent="exporter", memory_key=key
        )
        await space.review(str(row["memory_id"]), by=space.writer)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_S
    while True:
        out = await space.search(**FULL)
        dropped = out["retrieval_work"].get("review_filter_dropped")
        if len(out["results"]) == PAGE and dropped == len(by_a_pipeline):
            break
        assert loop.time() < deadline, (
            f"the attested rows' search copies never carried the flag: "
            f"{len(out['results'])} served, {dropped} dropped"
        )
        await asyncio.sleep(0.5)

    run = f"reviewed-{space.org[-8:]}"
    pools: dict[str, int] = {}
    for i in range(SEARCHES):
        out = await space.search(tag=f"{run}-filtered-{i}", **FULL)
        served = [h["memory_key"] for h in out["results"]]
        assert len(served) == PAGE and set(served) <= reviewed, served
        assert out["retrieval_work"]["review_filter_dropped"] == len(by_a_pipeline)
        # No statement of the filter failed: a leg's narrowing names a column its
        # statement reads, and the head read answered.
        notes = out.get("degraded") or []
        assert not [n for n in notes if "key_match" in n or "review_check" in n], notes
        # The key-match arm scored the pooled keys, by the statement that reads a column list.
        assert out["retrieval_work"].get("key_match_gate") == "pool_key", out["retrieval_work"]
        pools[f"{run}-filtered-{i}"] = int(out["retrieval_work"]["pool_top_k"])
        plain = await space.search(tag=f"{run}-plain-{i}", reviewed_only=False, **FULL)
        assert len(plain["results"]) == PAGE, [h["memory_key"] for h in plain["results"]]

    by_tag = _statements(ch_client, run)
    assert len(by_tag) == 2 * SEARCHES, sorted(by_tag)
    leg_bytes = {"filtered": 0, "plain": 0}
    for tag, statements in by_tag.items():
        leg_bytes[tag.split("-")[-2]] += sum(read for leg, _, read, _ in statements if leg)
        if tag in pools:
            # The pool's heads are read once, the dropped rows among them; a later read
            # is of the served page's rows.
            head_rows = sorted((rows for _, heads, _, rows in statements if heads), reverse=True)
            assert head_rows and PAGE < head_rows[0] <= pools[tag], (tag, head_rows, pools[tag])
            assert all(rows <= PAGE for rows in head_rows[1:]), (tag, head_rows)
    assert 0 < leg_bytes["filtered"] <= leg_bytes["plain"], leg_bytes


# not settings: the packs and the `search.query` calls of the test below, the calls of one
# round, and the rows of each kind
CALLS_EACH = 50
ROUND = 5
STEADY = [f"steady-{i}" for i in range(3)]
FLIPPED = [f"flipped-{i}" for i in range(3)]
# Never reviewed by another person: two rows nobody attested, one its own writer attested.
UNREVIEWED = ["unattested-0", "unattested-1", "by-a-pipeline"]
# Text of the planes that record no review: a working-memory block, a profile section and
# a document. A `reviewed_only` answer must hold none of it.
OTHER_PLANES = {
    "working_memory": "scratchnote-zq17 the export is paused for the audit",
    "profile": "personanote-zq18 the reader prefers the nightly export summary",
    "knowledge": "runbooknote-zq19 the billing export runs nightly per region",
}
# The sections a pack names as left out when the request asks for every section.
PACK_LEFT_OUT = {
    "skills",
    "other_namespaces",
    "working_memory",
    "profile",
    "namespace_health",
    "namespace_guide",
    "mentor",
    "memory_stack",
    "procedures",
    "knowledge",
    "conversations",
    "runs",
}
PACK_FILTERED = {"memories", "decisions", "taken_up_memories"}
NOT_RUN = {"results": [], "skipped": "reviewed_only"}


def _marker(key: str) -> str:
    """The words only `key`'s row holds."""
    return f"marker-{key}-{hashlib.sha256(key.encode()).hexdigest()[:10]}"


class _Reviews:
    """When each flipped row's review could be seen: from the start of the call that
    attested it to the return of the call that revoked it."""

    def __init__(self) -> None:
        self.spans: dict[str, list[list[float]]] = {key: [] for key in FLIPPED}

    def attesting(self, key: str, at: float) -> None:
        self.spans[key].append([at, float("inf")])

    def revoked(self, key: str, at: float) -> None:
        self.spans[key][-1][1] = at

    def possible(self, key: str, began: float, ended: float) -> bool:
        """Whether a call that ran from `began` to `ended` could have read a review."""
        return any(start <= ended and began <= end for start, end in self.spans[key])


def _check_pack(out: dict[str, Any]) -> None:
    assert "reviewed_only" not in (out.get("ignored_args") or [])
    assert set(out["sections"]) <= PACK_FILTERED, sorted(out["sections"])
    assert {b["section"] for b in out["blocks"]} <= PACK_FILTERED
    named = {n for n, meta in out["section_meta"].items() if meta == {"skipped": "reviewed_only"}}
    assert named == PACK_LEFT_OUT, sorted(named ^ PACK_LEFT_OUT)
    last = out["rendered"].rsplit("\n", 1)[-1]
    assert last.startswith("Left out (reviewed_only): ")
    assert set(last.split(": ", 1)[1].split(", ")) == PACK_LEFT_OUT
    # No tag of a section the answer names as left out.
    for name in PACK_LEFT_OUT:
        assert f"<{name}>" not in out["rendered"], name


def _check_query(out: dict[str, Any]) -> None:
    assert "reviewed_only" not in (out.get("ignored_args") or [])
    for name in ("knowledge", "profile", "conversations"):
        assert out[name] == NOT_RUN, (name, out[name])
    assert "tracker" not in out and "live" not in out


async def test_fifty_packs_with_the_filter_never_hold_an_unreviewed_row(space: _Space) -> None:
    """Fifty packs and fifty `search.query` calls with the field, in rounds, while the
    reviews of three rows are revoked and given again. Fails when an answer holds the
    text of a row no other person had reviewed at any time the call ran, of a row never
    reviewed, or of a working-memory block, a profile section or a document; when a
    section that did not run is not named; or when no answer served a reviewed row."""
    ids = {
        key: await space.write(key, f"{TOPIC} ({_marker(key)}).")
        for key in (*STEADY, *FLIPPED, *UNREVIEWED)
    }
    who = {"namespace": NS, "agent": "exporter"}
    await space.call(
        "working_memory.set", space.writer, **who, content=OTHER_PLANES["working_memory"]
    )
    await space.call(
        "profile.set", space.writer, **who, label="persona", value=OTHER_PLANES["profile"]
    )
    await space.call(
        "knowledge.add",
        space.writer,
        namespace=NS,
        source_uri="docs/export.md",
        content=f"{TOPIC}. {OTHER_PLANES['knowledge']}",
    )
    loop = asyncio.get_running_loop()
    reviews = _Reviews()
    for key in STEADY:
        await space.review(ids[key])
    for key in FLIPPED:
        reviews.attesting(key, loop.time())
        await space.review(ids[key])
    await space.review(ids["by-a-pipeline"], by=space.writer)
    await space.served({*STEADY, *FLIPPED}, top_k=10)

    calls: list[tuple[str, float, float, str]] = []  # the op, when it ran, its answer's text

    async def pack() -> None:
        began = loop.time()
        out = await space.call(
            "context.pack",
            space.writer,
            **who,
            query=TOPIC,
            top_k=10,
            reviewed_only=True,
            include_knowledge=True,
            include_conversations=True,
            include_runs=True,
        )
        _check_pack(out)
        calls.append(("context.pack", began, loop.time(), json.dumps(out)))

    async def query() -> None:
        began = loop.time()
        out = await space.call(
            "search.query",
            space.writer,
            **who,
            query=TOPIC,
            top_k=10,
            namespace_scope="this",
            reviewed_only=True,
        )
        _check_query(out)
        calls.append(("search.query", began, loop.time(), json.dumps(out)))

    rounds = CALLS_EACH // ROUND
    given = set(FLIPPED)  # the flipped rows that hold a review now
    for n in range(rounds):
        running = [asyncio.create_task(op()) for op in (pack, query) for _ in range(ROUND)]
        # While the round's calls run, one review is revoked and the one revoked a round
        # ago is given again; the last round revokes every one left and gives none back.
        last = n == rounds - 1
        for key in sorted(given) if last else [FLIPPED[n % len(FLIPPED)]]:
            await space.review(ids[key], revoke=True)
            reviews.revoked(key, loop.time())
            given.discard(key)
        if n and not last:
            again = FLIPPED[(n - 1) % len(FLIPPED)]
            reviews.attesting(again, loop.time())
            await space.review(ids[again])
            given.add(again)
        await asyncio.gather(*running)
    # Calls that began after every flipped review was revoked.
    settled = loop.time()
    await asyncio.gather(*(op() for op in (pack, query) for _ in range(2)))

    assert len([c for c in calls if c[0] == "context.pack"]) >= CALLS_EACH
    assert len([c for c in calls if c[0] == "search.query"]) >= CALLS_EACH
    for op, began, ended, text in calls:
        for key in UNREVIEWED:
            assert _marker(key) not in text, (op, key)
        for plane, words in OTHER_PLANES.items():
            assert words.split()[0] not in text, (op, plane)
        for key in FLIPPED:
            if _marker(key) in text:
                assert reviews.possible(key, began, ended), (op, key, began, ended)
    late = [text for _, began, _, text in calls if began > settled]
    assert len(late) == 4
    for text in late:
        assert not any(_marker(key) in text for key in FLIPPED)
        # The filter is not an empty answer: the rows still reviewed are served.
        assert all(_marker(key) in text for key in STEADY)
