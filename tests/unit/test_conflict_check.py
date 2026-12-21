"""The write-time conflict check: deterministic tiers only.

`check_on_commit` answers clear | merge | duplicate | conflict | refines |
rejected from cosine, canonical text and the namespace policy, with no LLM
call. The prefetch folds the namespace's write-time reads into one concurrent
round trip, and the check issues none of them again."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app import conflicts as cf
from server.memory.domain import conflicts as conflict_rules
from server.memory.domain.conflicts import ConflictPeer
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.settings import settings

_P1 = "11111111-1111-1111-1111-111111111111"


def _row(mid: str, key: str, value: str, dist: float, pinned: int = 0, run_id: str = "-") -> dict:
    return {
        "memory_id": mid,
        "memory_key": key,
        "value": value,
        "pinned": pinned,
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "run_id": run_id,
        "dist": dist,
        "scope_tags": [],
        "valid_at": None,
    }


class _RowsCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "loom.conflict_allowlist" in sql:
            return []
        return self.rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.sql.append(sql)
        return None


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> NS:
    e = NS(rows=[_row(_P1, "old_key", "PR 1 has a bug in the hash join", dist=0.08)])
    e.ch = _RowsCH(e.rows)
    monkeypatch.setattr(cf, "get_client", lambda: e.ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: e.ch)

    async def thr(*a: Any, **k: Any) -> float:
        return 0.85

    async def dthr(*a: Any, **k: Any) -> float:
        return 0.97

    async def allow(*a: Any, **k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "_resolve_threshold", thr)
    monkeypatch.setattr(cf, "_resolve_duplicate_threshold", dthr)
    monkeypatch.setattr(cf, "_allowlisted_keys", allow)
    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    return e


async def _check(value: str, **kw: Any) -> Any:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="ag",
        memory_type="semantic",
        memory_key="new_key",
        new_value=value,
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
    )
    base.update(kw)
    return await cf.check_on_commit(**base, write_scope=EVERYWHERE_KEY)


@pytest.mark.asyncio
async def test_a_close_but_different_pair_is_a_conflict(env: NS) -> None:
    res = await _check("PR 1 is about the merge join")
    assert res.verdict == "conflict" and [p.memory_id for p in res.peers] == [_P1]


@pytest.mark.asyncio
async def test_a_check_names_every_row_of_its_scope_it_reached_its_verdict_on(env: NS) -> None:
    """`read_ids` holds the id of each row the verdict was reached on, and not one of
    another scope: a batch's commit sends a gap that changed one of them back to its
    verdicts (`pg_admission.batch_gap_check`)."""
    other = _row("p2", "other_key", "PR 2 is about storage", dist=0.1)
    session = {
        **_row("p3", "s_key", "PR 1 is in review", dist=0.05),
        "scope_tags": ["scope:session"],
    }
    env.rows.extend([other, session])
    res = await _check("PR 1 is about the merge join")
    assert res.verdict == "conflict"
    assert res.read_ids == {_P1, "p2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["requirement", "hypothesis", "experiment"])
async def test_a_kind_peer_at_0_95_gives_a_clear_verdict(env: NS, kind: str) -> None:
    """A requirement, hypothesis or experiment is judged against no row under another key:
    a peer of its type at cosine 0.95 is no conflict, and no peer is read."""
    env.rows[:] = [_row(_P1, "exp:ledger-run-1", "Tried: 50 writers\nResult: p99 40 ms", dist=0.05)]
    res = await _check(
        "Tried: 50 writers\nResult: p99 90 ms", memory_type=kind, memory_key="exp:ledger-run-2"
    )
    assert (res.verdict, res.peers, res.review) == ("clear", [], False)
    assert env.ch.sql == []


@pytest.mark.asyncio
async def test_a_one_word_update_is_a_conflict_not_a_duplicate(env: NS) -> None:
    env.rows[:] = [
        _row(_P1, "moshe_kahlon_profession", "Moshe Kahlon works in the field of politician", 0.02)
    ]
    res = await _check("Moshe Kahlon works in the field of soldier", memory_key="kahlon_field")
    assert res.verdict == "conflict"


@pytest.mark.asyncio
async def test_templated_substitution_supersedes_under_newest_wins_only(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows[:] = [
        _row(
            _P1,
            "basketball_creat_in",
            "User read that basketball was created in the country of United States of America.",
            0.03,
        )
    ]
    new = "User read that basketball was created in the country of Soviet Union."

    async def newest(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", newest)
    res = await _check(new, memory_key="user_basketball_origin")
    assert res.verdict == "refines" and [p.memory_id for p in res.refined_peers] == [_P1]

    async def default(*a: Any, **k: Any) -> str:
        return ""

    monkeypatch.setattr(cf, "namespace_conflict_policy", default)
    assert (await _check(new, memory_key="user_basketball_origin")).verdict == "conflict"


def test_templated_substitution_shape() -> None:
    from server.memory.domain.conflicts import templated_substitution as ts

    assert ts(
        "User read that basketball was created in the country of United States of America.",
        "User read that basketball was created in the country of Soviet Union.",
    )
    assert ts(
        "The chairperson of Fatah is Mahmoud Abbas", "The chairperson of Fatah is Moshe Kahlon"
    )
    assert not ts("User likes the beach.", "This user enjoys spending time by the seashore.")
    assert not ts("PR 1 has a bug", "PR 1 has a bug: the root cause is a missing null check")


def test_duplicate_step_requires_the_same_content_words() -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words("The user likes hiking", "user likes hiking.")
    assert same_content_words(
        "PR 1 has a bug", "PR 1 has a bug: the root cause is a missing null check"
    )
    assert not same_content_words("Nolan Pierce is 26 years old", "Nolan Pierce is 27 years old")
    assert not same_content_words(
        "Moshe Kahlon works in the field of politician",
        "Moshe Kahlon works in the field of soldier",
    )
    # A new value in new words is an update, not a paraphrase.
    assert not same_content_words("my PB is 27:10", "beat my PB, 26:30")
    assert same_content_words("my PB is 27:10", "my PB is 27:10 in the 5k")
    # A value spelt another way reads as a new one, so the pair goes to the conflict check;
    # a currency is part of the value.
    assert not same_content_words("the plan costs $40", "the plan costs 40 dollars")
    assert not same_content_words("the plan costs $40", "the plan costs €40")
    # a thousands separator is not
    assert same_content_words("the plan has 1,000 seats", "the plan has 1000 seats")
    assert not same_content_words("the plan has 1,000 seats", "the plan has 1,500 seats")


# Restatements that differ only in number: a noun whose singular ends in "e", one of
# four letters, one ending in "-ing" or "-y", a verb that agrees with its subject, an
# acronym's plural and a singular that ends in "s".
_NUMBER_ONLY = [
    (
        "The payments team owns the billing service and answers its pages",
        "The payments team owns the billing services and answers its pages",
    ),
    (
        "The ingest worker retries the failed job three times before it parks the batch",
        "The ingest worker retries the failed jobs three times before it parks the batch",
    ),
    (
        "Deploys go out after the weekly release review meeting",
        "Deploys go out after the weekly release review meetings",
    ),
    (
        "The retention policy applies to every namespace",
        "The retention policies apply to every namespace",
    ),
    (
        "Every night the integration test runs against a private ClickHouse",
        "Every night the integration tests run against a private ClickHouse",
    ),
    ("The extractor reads the uploaded PDF", "The extractor reads the uploaded PDFs"),
    ("The tracker syncs the issue status", "The tracker syncs the issue statuses"),
    ("The worker reads from the event bus", "The worker reads from the event buses"),
]


# Other forms of one word: a verb's tenses (a short base that drops its "e" or turns its
# "y", one that doubles its last consonant, one whose base ends in "ing", "ed", "ee",
# "ue" or "ie"), and plurals of words ending in a vowel or "e" after "ch".
_OTHER_FORMS = [
    ("The nightly job deletes expired sessions", "The nightly job deleted expired sessions"),
    ("The importer brings the history in", "The importer is bringing the history in"),
    ("The pass exceeds its budget", "The pass exceeded its budget"),
    ("The release manager saves the deploy notes", "The release manager saved the deploy notes"),
    ("The client tries the primary region first", "The client tried the primary region first"),
    ("The importer relies on the manifest", "The importer relied on the manifest"),
    ("The deploy pins the old workers", "The deploy pinned the old workers"),
    ("The bot commits the generated files", "The bot committed the generated files"),
    ("The script uses the staging bucket", "The script is using the staging bucket"),
    ("The owners agree on the schema", "The owners agreed on the schema"),
    ("The new row supersedes the old one", "The new row superseded the old one"),
    ("The worker retries the failed job", "The worker retried the failed job"),
    ("The script creates the bucket", "The script is creating the bucket"),
    ("The rule applies to every namespace", "The rule applied to every namespace"),
    ("The dashboard menu lists the reports", "The dashboard menus list the reports"),
    ("The public api returns JSON", "The public apis return JSON"),
    ("Clear the cache after each deploy", "Clear the caches after each deploy"),
    ("The worker embeds each row", "The worker embedded each row"),
    ("The runbook states the limit", "The runbook stated the limit"),
    ("The worker ties each row to its source", "The worker tied each row to its source"),
    ("The scheduler queues each task", "The scheduler queued each task"),
]


@pytest.mark.parametrize(("old", "new"), _NUMBER_ONLY + _OTHER_FORMS)
def test_forms_of_one_word_are_the_same_content_word(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words, templated_substitution

    assert same_content_words(old, new) and same_content_words(new, old)
    # the same statement with another form of a word has no other fill
    assert not templated_substitution(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "Every night the integration test runs against a private ClickHouse",
            "The integration test runs against a private ClickHouse every night",
        ),
        ("The cache layer uses Redis", "the cache layer uses redis for sessions"),
        ("Release notes go in the changelog", "The release notes go in the changelog"),
        ("Deploys wait for the release review", "The deploy waits for the release review"),
    ],
)
def test_a_word_in_another_case_is_the_same_word(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words, templated_substitution

    assert same_content_words(old, new) and same_content_words(new, old)
    assert not templated_substitution(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Serve the dashboard over http", "Serve the dashboard over https"),
        ("The new feed loads first", "The news feed loads first"),
        # a word and the same word plus "e" stay apart unless a cut tail left the shorter
        ("The worker flushes its state every minute", "The worker flushes its stats every minute"),
        ("The control plane runs on one node", "The control plans run on one node"),
        ("The dashboard keeps the theme", "The dashboard keeps them"),
        ("The crawler keeps each scrape", "The crawler keeps each scrap"),
        # a doubled consonant never stands for a word ending in "e"
        ("The crawler scraped the page", "The crawler scrapped the page"),
        (
            "Planning jobs run on the control plane",
            "Planning jobs run on the control node",
        ),
        ("The parser reads the local file", "The parser reads the locale file"),
        # a name that ends in "y", "ie" or "e", and a protocol whose "s" makes another one
        ("The billing on-call is Katie", "The billing on-call is Katy"),
        ("The billing on-call is Kelly", "The billing on-call is Kelli"),
        ("The billing on-call is Simon", "The billing on-call is Simone"),
        ("The release owner is Justin", "The release owner is Justine"),
        ("Mail goes out over SMTP", "Mail goes out over SMTPS"),
    ],
)
def test_different_words_stay_apart(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert not same_content_words(old, new)


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _NUMBER_ONLY)
async def test_a_restatement_in_another_number_above_the_duplicate_gate_is_a_duplicate(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, res.duplicate_of_id) == ("duplicate", _P1)


# A statement and its negation: the negated side holds every content word of the other.
_NEGATED = [
    (
        "The ingest worker supports resumable uploads",
        "The ingest worker does not support resumable uploads",
    ),
    (
        "The search service caches empty results",
        "The search service never caches empty results",
    ),
    ("The importer skips failed uploads", "The importer doesn't skip failed uploads"),
    ("The bot merged its own pull requests", "The bot hasn't merged its own pull requests"),
    ("Deploys wait for a review", "Deploys don\u2019t wait for a review"),
    ("Deploys need a review", "Deploys need no review"),
    ("The workers retry uploads", "None of the workers retry uploads"),
    (
        "The importer retries uploads and downloads",
        "The importer retries neither uploads nor downloads",
    ),
    ("The importer skips failed uploads", "The importer doesnt skip failed uploads"),
    ("The build starts on push", "The build wont start on push"),
    ("Uploads are resumable in Safari", "Uploads are resumable (not in Safari)"),
    # a negation left only in an aside: the main clauses say the opposite
    (
        "The ingest worker does not support resumable uploads",
        "The ingest worker supports resumable uploads (updated from does not support them)",
    ),
    ("Uploads are resumable (not in Safari)", "Uploads are not resumable"),
    # every form of a negation counts, "just" and "only" after it too
    ("Agents push to main", "Agents can't just push to main"),
    ("Agents push to main", "Agents should not just push to main"),
    ("Agents push to main", "Agents must not just push to main"),
    ("Agents push to main", "Agents will not just push to main"),
    ("Agents push to main", "Agents won't just push to main"),
    ("Uploads are only resumable in Chrome", "Uploads are not only resumable in Chrome"),
    ("The alert log is read", "The alert log is read by no-one"),
    ("The worker retries uploads", "The workers don't retry uploads"),
    # an aside that qualifies the statement is no history
    ("Uploads resume in Safari", "Uploads resume in Safari (was not tested in Safari)"),
    # a word that only reads as a negation on both sides does not hide the real one
    ("The Stop hook captures the transcript", "The Stop hook does not capture the transcript"),
    ("The tokenizer drops stop words", "The tokenizer no longer drops stop words"),
    ("The janitor removes stopped containers", "The janitor does not remove stopped containers"),
    # negations are counted, so a second one beside a look-alike is no restatement
    ("The lookup returns None", "The lookup does not return None"),
]


@pytest.mark.parametrize(("old", "new"), _NEGATED)
def test_a_negation_on_one_side_only_is_not_the_same_content(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert not same_content_words(old, new) and not same_content_words(new, old)


def test_a_restatement_that_adds_a_negated_clause_is_not_the_same_content() -> None:
    from server.memory.domain.conflicts import same_content_words

    # the cautious side: the added clause goes to the conflict check, not hidden as a
    # duplicate of the shorter statement
    assert not same_content_words(
        "PR 1 has a bug in the hash join",
        "PR 1 has a bug in the hash join; it does not affect the merge join",
    )


@pytest.mark.parametrize("aside", ["(updated from none)", "(updated from does not support them)"])
def test_the_old_value_an_update_names_is_no_negation(aside: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    plain = "The ingest worker supports resumable uploads"
    assert same_content_words(plain, f"{plain} {aside}")
    assert same_content_words(f"{plain} {aside}", plain)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "The importer stops retrying after three failures",
            "The importer stopped retrying after three failures",
        ),
        ("The worker quits after an hour", "The worker quit after an hour"),
    ],
)
def test_every_form_of_stop_or_quit_is_the_same_negation(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new) and same_content_words(new, old)


# one negation in other words: every negation word reads as "not"
_SAME_NEGATION = [
    ("The importer does not skip failed uploads", "The importer never skips failed uploads"),
    ("The importer doesn't skip failed uploads", "The importer does not skip failed uploads"),
]


@pytest.mark.parametrize(("old", "new"), _SAME_NEGATION)
def test_one_negation_in_other_words_is_the_same_content(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new) and same_content_words(new, old)


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _SAME_NEGATION)
async def test_one_negation_in_other_words_above_the_duplicate_gate_is_a_duplicate(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, res.duplicate_of_id) == ("duplicate", _P1)


def test_a_negation_on_both_sides_is_judged_by_its_words() -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(
        "The ingest worker does not support resumable uploads",
        "The ingest worker does not support resumable uploads from the browser",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _NEGATED)
async def test_a_negation_above_the_duplicate_gate_is_a_conflict(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, [p.memory_id for p in res.peers]) == ("conflict", [_P1])


def test_later_valid_peers_needs_both_dates() -> None:
    from server.memory.domain.conflicts import later_valid_peers

    def peer(mid: str, valid_at: Any) -> ConflictPeer:
        return ConflictPeer(mid, "k", 0.9, False, "c", valid_at=valid_at)

    d18, d27 = datetime(2022, 12, 18), datetime(2022, 12, 27)
    peers = [peer("later", d27), peer("earlier", d18), peer("undated", None)]
    assert [p.memory_id for p in later_valid_peers(peers, d18)] == ["later"]
    assert later_valid_peers(peers, d27) == []
    assert later_valid_peers(peers, None) == []  # new row undated: arrival order


# --- prefetch: the namespace's write-time reads in one round trip ------------


@pytest.mark.asyncio
async def test_prefetch_reads_type_row_namespace_row_and_allowlist_once(monkeypatch) -> None:
    ch = _RowsCH([])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _thr(default: float, *a: Any, **k: Any) -> float:
        return default

    monkeypatch.setattr(
        "server.memory.app.embedder_calibration.effective_conflict_threshold_for_ns", _thr
    )
    monkeypatch.setattr(
        "server.memory.app.embedder_calibration.effective_duplicate_threshold_for_ns", _thr
    )
    cfg = await cf.prefetch_write_config("o", "n", "semantic", "k1")
    assert cfg.threshold == settings.conflict_threshold
    assert cfg.duplicate_threshold == settings.duplicate_threshold
    assert cfg.policy == "auto_reinforce" and cfg.allowlisted == {}
    assert cfg.memory_type == "semantic" and cfg.type_config is not None
    tables = [
        t
        for t in ("loom.namespace_types", "loom.namespaces", "loom.conflict_allowlist")
        if any(t in s for s in ch.sql)
    ]
    assert len(ch.sql) == 3 and len(tables) == 3, ch.sql


@pytest.mark.asyncio
async def test_the_check_with_prefetched_config_issues_only_the_peer_statement(monkeypatch) -> None:
    ch = _RowsCH([_row(_P1, "old_key", "PR 1 has a bug in the hash join", dist=0.08)])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def cached_method(org: str, namespace: str) -> str:
        return "codes_first"

    # The vector method comes from the org's state, which is cached across writes.
    monkeypatch.setattr(cf, "_serving_method", cached_method)
    cfg = conflict_rules.WriteConfig(0.85, 0.97, "auto_reinforce", {}, None, "semantic")
    res = await _check("PR 1 is about the merge join", **cfg.check_kwargs())
    assert res.verdict == "conflict"
    # The peer read is two statements — the vectors, then the candidates' rows.
    assert len(ch.sql) == 2 and "loom.memory_embeddings" in ch.sql[0], ch.sql
    assert "{ids:Array(Tuple" in ch.sql[1], ch.sql


@pytest.mark.asyncio
async def test_a_failed_prefetch_falls_back_to_per_read(monkeypatch) -> None:
    class Boom:
        async def query_one(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

        async def query_all(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

    monkeypatch.setattr(cf, "get_client", lambda: Boom())
    monkeypatch.setattr("server.core.ch.get_client", lambda: Boom())
    cfg = await cf.prefetch_write_config("o", "n", "semantic", "k1")
    assert cfg == conflict_rules.WriteConfig()
    assert all(v is None for v in cfg.check_kwargs().values())


# --- an update retires its predecessor whatever the changed fill: a number, a None ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("The office lease ends in 2025", "The office lease ends in 2027"),
        ("The team standup is at 10:00 on Mondays", "The team standup is at 11:30 on Mondays"),
        ("The default value of max_retries is None", "The default value of max_retries is 5"),
        (
            "Without a config file the default timeout is None",
            "Without a config file the default timeout is 30",
        ),
    ],
)
async def test_a_changed_fill_is_an_update_under_newest_wins(
    env: NS, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "office_lease_end", old, 0.03)]

    async def newest(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", newest)
    res = await _check(new, memory_key="lease_end")
    assert res.verdict == "refines" and [p.memory_id for p in res.refined_peers] == [_P1]


@pytest.mark.asyncio
async def test_a_rescheduled_date_retires_the_old_row(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.app.ops as ops
    import server.memory.store as repo

    victims: list[Any] = []

    async def supersede(org: str, v: list[dict[str, Any]], **_kw: Any) -> int:
        victims.extend(v)
        return len(v)

    async def no_row(*a: Any, **k: Any) -> None:
        return None

    async def link(inp: Any) -> Any:
        return NS(linked=True)

    monkeypatch.setattr(repo, "supersede_duplicates", supersede)
    monkeypatch.setattr(repo, "get_by_id", no_row)
    monkeypatch.setattr(ops, "handle_memory_link", link)
    old = ConflictPeer(
        "p1",
        "standup_time",
        0.9,
        False,
        "c",
        agent="ag",
        user_id="u",
        session_id="s",
        value="Standup is on 2026-03-04 at 10:00",
    )
    await cf.apply_refines(
        org="o",
        namespace="ns",
        new_memory_id="n1",
        new_memory_key="standup_day",
        refined_peers=[old],
        ch=object(),
    )
    assert [v["memory_id"] for v in victims] == ["p1"], "the old date does not stay live"


@pytest.mark.asyncio
async def test_a_peer_erased_from_the_postgres_authority_is_no_peer(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse still holds an erased memory until the erasure's ClickHouse steps run:
    a verdict reached on it would be refused at commit again and again."""
    from server.memory.store import pg_memory
    from server.settings import settings

    asked: list[list[str]] = []

    async def _erased(org: str, namespace: str, ids: list[str]) -> set[str]:
        asked.append(ids)
        return set(ids)

    async def _heads(keys: Any, **k: Any) -> dict[Any, Any]:
        # The candidates' heads, which stage B reads under this authority.
        return {i: {**r, "memory_type": "semantic", "tags": []} for i, r in enumerate(env.rows)}

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "erased_ids", _erased)
    monkeypatch.setattr(pg_memory, "heads_by_keys", _heads)
    res = await _check("PR 1 is about the merge join")
    assert asked == [[_P1]], "the peer reached the erasure check"
    assert res.verdict == "clear" and res.peers == []


@pytest.mark.asyncio
async def test_check_on_commit_with_the_callers_peer_rows_issues_no_peer_statement(
    monkeypatch,
) -> None:
    """The Postgres authority passes the peers it read (`candidate_rows`)."""
    ch = _RowsCH([])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    res = await cf.check_on_commit(
        write_scope=EVERYWHERE_KEY,
        new_user_id="-",
        org="o",
        namespace="ns",
        agent="a",
        memory_type="semantic",
        memory_key="user_home_city",
        new_value="Lisbon",
        new_embedding=[0.1, 0.2],
        candidate_rows=[_row("p1", "user_city", "Lisbon", dist=0.05)],
        resolved_threshold=0.85,
        resolved_policy="auto_reinforce",
    )
    # Only the allowlist read hit ClickHouse; no threshold lookups, no peer statement.
    assert ch.sql and all("conflict_allowlist" in sql for sql in ch.sql)
    assert res.verdict == "merge" and res.peers[0].memory_key == "user_city"


@pytest.mark.asyncio
async def test_checks_against_bound_pairs_make_the_same_number_of_statements(
    monkeypatch,
) -> None:
    """A check passed the peers its caller read (`candidate_rows`): an allowed pair that
    holds hashes is judged on values the check already holds, so it costs no statement a
    pair without hashes does not."""

    async def statements(hashes: tuple[str, str] | None) -> tuple[int, str]:
        ch = _RowsCH([])

        async def query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            ch.sql.append(sql)
            assert "loom.conflict_allowlist" in sql, "the peers were passed in"
            if hashes is None:
                return []
            pair = {"memory_key_a": "city", "memory_key_b": (params or {})["k"]}
            return [{**pair, "content_sha256_a": hashes[0], "content_sha256_b": hashes[1]}]

        ch.query_all = query_all  # type: ignore[method-assign]
        monkeypatch.setattr(cf, "get_client", lambda: ch)
        res = await cf.check_on_commit(
            write_scope=EVERYWHERE_KEY,
            new_user_id="-",
            org="o",
            namespace="ns",
            agent="a",
            memory_type="semantic",
            memory_key="home_city",
            new_value='"Porto"',
            new_embedding=[0.1, 0.2],
            candidate_rows=[_row("p1", "city", '"Lisbon"', dist=0.05)],
            resolved_threshold=0.85,
            resolved_policy="auto_reinforce",
        )
        return len(ch.sql), res.verdict

    from server.core.hashing import sha256_value_json

    lisbon, porto = sha256_value_json('"Lisbon"'), sha256_value_json('"Porto"')
    by_key, exempt = await statements(("", ""))
    bound, allowed = await statements((lisbon, porto))
    assert (exempt, allowed) == ("clear", "clear")
    assert bound == by_key > 0, "an exempt write costs what it cost under a pair by key"
    # A pair bound to other text exempts nothing: the write costs what it costs with no pair.
    no_pair, flagged = await statements(None)
    edited, judged = await statements((lisbon, "f" * 64))
    assert (flagged, judged) == ("conflict", "conflict")
    assert edited == no_pair


def test_a_fact_with_an_end_and_no_start_is_dated_a_second_before_its_end() -> None:
    """`memory.set` and `memory.bulk_set` order a new fact against its peers by this date:
    its start, else, for a fact with an end and no start, a second before that end, so a
    peer that starts at or after the end (the fact that replaced it, or a later plan) is
    later and never retired by it. Fails when such a fact is undated, or dated at its end,
    where a successor dated at that end is not later."""
    end = datetime(2026, 3, 1)
    date = conflict_rules.conflict_date
    assert date(datetime(2025, 1, 1), end) == datetime(2025, 1, 1)
    assert date(None, end) == datetime(2026, 2, 28, 23, 59, 59)
    assert date(None, None) is None
    successor = ConflictPeer(
        memory_id="p", memory_key="k", similarity=0.9, pinned=False, canonical="v", valid_at=end
    )
    assert conflict_rules.later_valid_peers([successor], date(None, end)) == [successor]
    coming = datetime(2027, 3, 1)
    plan = replace(successor, valid_at=datetime(2027, 4, 1))
    assert conflict_rules.later_valid_peers([plan], date(None, coming)) == [plan]
    # An end with an offset is compared in UTC: midnight at +09:00 is 15:00 the day before.
    tokyo = datetime(2027, 3, 1, tzinfo=timezone(timedelta(hours=9)))
    evening = replace(successor, valid_at=datetime(2027, 2, 28, 18))
    assert conflict_rules.later_valid_peers([evening], date(None, tokyo)) == [evening]
