"""run.retract_credit's handler, the labels the closer ops stamp so it can find
them, the inserts that keep those stamps through a stale column list, run.complete's
`memories_delivered` bound and the Python SDK's wrappers. The statements themselves
run on clickhouse-local in test_usage_credit_retraction_sql.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.auth import authz
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.memory.api.models_temporal import MemoryOutcomeInput, MemoryOutcomeRunInput
from server.memory.app.run_feedback import CreditRetraction
from server.memory.store import usage_credit
from server.tasks.api.models_run import RunCompleteInput, RunRetractCreditInput

NOW = datetime(2026, 3, 1, 12, 0, 0)
STARTED = datetime(2026, 2, 27, 8, 0, 0)


class _FakeCH:
    def __init__(self) -> None:
        self.one: list[dict[str, Any] | None] = []
        self.all: list[list[dict[str, Any]]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]], Any]] = []

    async def query_one(self, sql, params=None):
        return self.one.pop(0) if self.one else None

    async def query_all(self, sql, params=None):
        return self.all.pop(0) if self.all else []

    async def insert(self, table, rows, settings=None, *, required_columns=frozenset()):
        self.inserted.append((table, rows, settings))
        self.required = required_columns

    async def execute(self, sql, params=None):
        return None


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    """The handler with its collaborators scripted: the run row, the admin gate, the
    caller's principal, the directory row that ties its spellings (`directory`, an
    exception when the read fails) and the retraction itself (which records the scope
    it got)."""
    from server.auth import aliases
    from server.memory.app import provenance, run_feedback
    from server.tasks.app import run as h
    from server.tasks.store import runs as runs_store

    state: dict[str, Any] = {
        "run": {"run_id": "r1", "started_at": STARTED},
        "admin": False,
        "directory": [{"owner_email": "alice", "contact_email": "Alice@Example.test"}],
    }
    calls: list[dict[str, Any]] = []

    async def fetch_run(ch, org, namespace, run_id):
        return state["run"]

    async def row_reach(org, namespace, role):
        return state["admin"]  # None: the grant read failed

    async def directory(org, subject, ch, *, verified=True, conn=None):
        if isinstance(state["directory"], Exception):
            raise state["directory"]
        return state["directory"]

    async def retract(org, namespace, **kw):
        calls.append({"org": org, "namespace": namespace, **kw})
        return CreditRetraction(used=2, evidence=1, harm=0, events_written=3, more=False)

    monkeypatch.setattr(runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(aliases, "_rows", directory)
    # The token's actor: the labels' stamp (`label_actor`) and the retraction's reads follow it.
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": "human:alice")
    monkeypatch.setattr(run_feedback, "retract_credit", retract)
    monkeypatch.setattr(h, "_now", lambda: NOW)
    with patch.object(h, "get_client", return_value=_FakeCH()):
        yield h, state, calls


async def test_a_writer_retracts_its_own_labels_on_the_run(env) -> None:
    h, _, calls = env
    out = await h.handle_run_retract_credit(
        RunRetractCreditInput(org="o", namespace="n", run_id="r1")
    )
    assert (out.run_id, out.used_retracted, out.evidence_retracted, out.events_written) == (
        "r1",
        2,
        1,
        3,
    )
    (call,) = calls
    # From the epoch: a label can predate the run's ledger row.
    assert call["run_id"] == "r1" and call["ts_from"] == datetime(1970, 1, 1)
    # Every spelling of the caller's own principal, never another's.
    assert call["actors"] == ["human:alice", "human:alice@example.test"]
    assert call["dry_run"] is False and call["limit"] == h.RETRACT_MAX_LABELS


async def test_an_admin_retracts_every_principals_labels_on_the_run(env) -> None:
    h, state, calls = env
    state["admin"] = True
    await h.handle_run_retract_credit(RunRetractCreditInput(org="o", namespace="n", run_id="r1"))
    assert calls[0]["actors"] is None


@pytest.mark.parametrize("run", [None, {"run_id": "r1", "user_id": "bob", "session_id": "s"}])
async def test_a_missing_or_out_of_scope_run_answers_not_found(env, monkeypatch, run) -> None:
    h, state, calls = env
    state["run"] = run
    if run is not None:
        monkeypatch.setattr(h, "_run_in_scope", lambda r: False)
    with pytest.raises(NotFoundError):
        await h.handle_run_retract_credit(
            RunRetractCreditInput(org="o", namespace="n", run_id="r1")
        )
    assert calls == []


async def test_an_admin_reaches_labels_whose_run_has_no_ledger_row(env) -> None:
    """A label's run may be any id a header or a search trace named: a namespace admin
    cancels every principal's labels on it with no ledger row to start the read from."""
    h, state, calls = env
    state["run"], state["admin"] = None, True
    out = await h.handle_run_retract_credit(
        RunRetractCreditInput(org="o", namespace="n", run_id="r1")
    )
    assert (out.used_retracted, out.events_written) == (2, 3)
    (call,) = calls
    assert (call["run_id"], call["actors"], call["ts_from"]) == ("r1", None, datetime(1970, 1, 1))


@pytest.mark.parametrize("admin", [True, False])
async def test_a_call_for_the_erasure_placeholder_run_finds_it_missing(env, admin) -> None:
    """A user erasure writes `ERASED` as the run of every label it scrubs that names a run,
    so the run form answers that run as missing and cancels nothing: an admin's call would
    take the credit of every such label any erasure scrubbed in the namespace. A writer's
    call for a run a client named so answers the same."""
    from server.erasure.domain.scopes import ERASED

    h, state, calls = env
    state["admin"], state["run"] = (
        admin,
        None if admin else {"run_id": ERASED, "started_at": STARTED},
    )
    with pytest.raises(NotFoundError):
        await h.handle_run_retract_credit(
            RunRetractCreditInput(org="o", namespace="n", run_id=ERASED)
        )
    assert calls == []


@pytest.mark.parametrize("run", [None, {"run_id": "r1", "started_at": STARTED}])
async def test_an_admin_gate_whose_grant_read_failed_refuses_with_a_503(env, run) -> None:
    """The admin gate decides the answer: a 404 for a run with no ledger row, or only the
    caller's own labels. When the grant read behind it failed, the call answers a
    retryable 503 that names neither the run nor its namespace, and cancels nothing: read
    as "not an admin", it cancelled only the admin's own labels and answered 200."""
    h, state, calls = env
    state["run"], state["admin"] = run, None
    with pytest.raises(BackendUnavailableError) as refused:
        await h.handle_run_retract_credit(
            RunRetractCreditInput(org="o", namespace="n", run_id="r1")
        )
    assert "r1" not in refused.value.message and "o/n" not in refused.value.message
    assert calls == []


@pytest.mark.parametrize("form", ["run", "window"])
async def test_a_callers_spellings_that_could_not_be_read_refuse_with_a_503(env, form) -> None:
    """A writer's run form and every window form cancel the caller's labels under each
    spelling the directory ties to it. When that read fails, the call answers a retryable
    503 and cancels nothing: read as the token's spelling alone, it left the person's
    labels under their other spelling credited and answered 200."""
    h, state, calls = env
    state["directory"] = RuntimeError("Code: 210. Connection refused (ch-internal-7:9440)")
    inp = (
        RunRetractCreditInput(org="o", namespace="n", run_id="r1")
        if form == "run"
        else RunRetractCreditInput(org="o", namespace="n", since=NOW - timedelta(days=3))
    )
    with pytest.raises(BackendUnavailableError) as refused:
        await h.handle_run_retract_credit(inp)
    assert refused.value.message == "the caller's spellings could not be read; retry"
    assert calls == []


async def test_a_label_posted_under_one_case_is_the_callers_own_in_another(monkeypatch) -> None:
    """A subject is one principal in any case. A label posted under a token for
    `Alice@Example.test` is stamped case-folded, and a token for `alice@example.test`
    retracts it: its spellings, the directory's login handle among them, are matched
    case-folded."""
    from server.auth import aliases
    from server.memory.app.provenance import label_actor
    from server.tasks.app import run as h
    from tests.unit.principals import acting_as, principal

    async def directory(org, subject, ch, *, verified=True, conn=None):
        return [{"owner_email": "Alice", "contact_email": "Alice@Example.test"}]

    monkeypatch.setattr(aliases, "_rows", directory)
    person = {"org": "o", "namespaces": ("n",), "service_account": False}
    with acting_as(principal("writer", subject="Alice@Example.test", **person)):
        posted = label_actor()
    with acting_as(principal("writer", subject="alice@example.test", **person)):
        actors = await h._caller_actors("o")
    assert posted == "human:alice@example.test"
    assert actors == ["human:alice@example.test", "human:alice"]


async def test_the_callers_directory_read_takes_the_tokens_own_spelling(monkeypatch) -> None:
    """The directory matches a subject under ClickHouse's ASCII `lower()`, so a stored
    `Ömer@x.test` is reached by the token's `Ömer@x.test` and missed by its case-folded
    `ömer@x.test`. The caller's principals take the login handle the token's own spelling
    ties to it."""
    from server.auth import aliases
    from server.tasks.app import run as h
    from tests.unit.principals import acting_as, principal

    stored = {"owner_email": "omer", "contact_email": "Ömer@x.test"}

    def ascii_lower(s: str) -> str:
        return "".join(c.lower() if c.isascii() else c for c in s)

    async def directory(org, subject, ch, *, verified=True, conn=None):
        spellings = {ascii_lower(stored["owner_email"]), ascii_lower(stored["contact_email"])}
        return [stored] if ascii_lower(subject) in spellings else []

    monkeypatch.setattr(aliases, "_rows", directory)
    person = {"org": "o", "namespaces": ("n",), "service_account": False}
    with acting_as(principal("writer", subject="Ömer@x.test", **person)):
        actors = await h._caller_actors("o")
    assert actors == ["human:ömer@x.test", "human:omer"]


@pytest.mark.parametrize(
    ("subject", "user_id"),
    [("Alice@Example.test", "Alice@Example.test"), ("Σ_ops", "Σ_ops"), ("user:Σ9", "Σ9")],
)
async def test_a_label_is_among_the_principals_its_users_erasure_and_retraction_match(
    monkeypatch: pytest.MonkeyPatch, subject: str, user_id: str
) -> None:
    """The stamp, the user erasure's principals and the caller's own fold a principal
    alike. A capital sigma lowers to `ς` at a word's end and to `σ` elsewhere, so a stamp
    lowered with its prefix (`human:ς_ops`) and a spelling lowered before it was prefixed
    (`human:σ_ops`) differ; case-folded, both are `σ`. An end user's token (`user:Σ9`)
    stamps the principal its erasure (user id `Σ9`) builds as `human:user:<id>`."""
    from server.auth import aliases
    from server.erasure.app import saga_steps
    from server.erasure.store.predicates import label_actors
    from server.memory.app.provenance import label_actor
    from server.tasks.app import run as h
    from tests.unit.principals import acting_as, principal

    async def directory(org, subject, ch, *, verified=True, conn=None):
        return []

    monkeypatch.setattr(aliases, "_rows", directory)
    token = principal("writer", subject=subject, org="o", namespaces=("n",), service_account=False)
    with acting_as(token):
        posted = label_actor()
        mine = await h._caller_actors("o")
    assert posted in label_actors(await saga_steps.folded_spellings("o", user_id))
    assert posted in mine


async def test_a_label_a_trusted_caller_posts_for_a_person_is_the_persons_to_erase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) runs as the person's
    subject under the bearer's service account kind (`effective_auth` replaces only the
    subject), so its label is stamped `process:<the person's spelling>`: the person's user
    erasure matches it, and the trusted caller acting for the person retracts it."""
    from server.auth import aliases, gateway
    from server.erasure.app import saga_steps
    from server.erasure.store.predicates import label_actors
    from server.memory.app.provenance import label_actor
    from server.settings import settings
    from server.tasks.app import run as h
    from tests.unit.principals import acting_as, principal

    async def directory(org, subject, ch, *, verified=True, conn=None):
        return []

    monkeypatch.setattr(aliases, "_rows", directory)
    monkeypatch.setattr(settings, "trusted_callers", "sa:aggregator")
    bearer = principal("writer", subject="sa:aggregator", org="o", namespaces=("n",))
    assert bearer.is_service_account
    with acting_as(gateway.effective_auth(bearer, "alice@example.com")):
        posted = label_actor()
        mine = await h._caller_actors("o")
    assert posted == "process:alice@example.com"
    assert posted in label_actors(await saga_steps.folded_spellings("o", "alice@example.com"))
    assert posted in mine
    # The person's own token keeps its kind and does not reach the trusted caller's label.
    person = principal(
        "writer", subject="alice@example.com", org="o", namespaces=("n",), service_account=False
    )
    with acting_as(person):
        assert posted not in await h._caller_actors("o")


@pytest.mark.parametrize("labelled", [False, True])
async def test_an_admin_finds_a_run_with_no_row_missing_only_without_labels(
    env, monkeypatch, labelled
) -> None:
    """No ledger row and no label answers as a missing run; labels already netted to
    zero answer zero, as a second retraction of a run does."""
    from server.memory.app import run_feedback

    h, state, calls = env
    state["run"], state["admin"] = None, True

    async def retract(org, namespace, **kw):
        calls.append(kw)
        return CreditRetraction(used=0, evidence=0, harm=0, events_written=0, more=False)

    async def run_has_labels(org, namespace, run_id, *, ch=None):
        return labelled

    monkeypatch.setattr(run_feedback, "retract_credit", retract)
    monkeypatch.setattr(run_feedback, "run_has_labels", run_has_labels)
    body = RunRetractCreditInput(org="o", namespace="n", run_id="r1", dry_run=True)
    if labelled:
        out = await h.handle_run_retract_credit(body)
        assert (out.used_retracted, out.events_written) == (0, 0)
    else:
        with pytest.raises(NotFoundError):
            await h.handle_run_retract_credit(body)
    assert len(calls) == 1


async def test_the_window_form_keeps_to_the_callers_labels_even_for_an_admin(env) -> None:
    h, state, calls = env
    state["admin"] = True
    since = NOW - timedelta(days=3)
    out = await h.handle_run_retract_credit(
        RunRetractCreditInput(org="o", namespace="n", since=since, dry_run=True)
    )
    assert out.run_id == "" and out.dry_run is True
    (call,) = calls
    assert (call["since"], call["until"]) == (since, NOW)
    # A day of slack on `ts`, for a compensation another replica wrote with a clock behind.
    assert call["ts_from"] == since - timedelta(days=1)
    assert call["actors"] == ["human:alice", "human:alice@example.test"]
    assert "run_id" not in call and call["dry_run"] is True


async def test_a_window_ending_after_now_ends_now(env) -> None:
    h, _, calls = env
    await h.handle_run_retract_credit(
        RunRetractCreditInput(
            org="o", namespace="n", since=NOW - timedelta(days=1), until=NOW + timedelta(days=5)
        )
    )
    assert calls[0]["until"] == NOW


async def test_a_window_ending_now_takes_the_labels_of_the_current_second(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label credited a moment ago carries the current whole second: the window's end
    is the next whole second, not now rounded down to the one the label is in."""
    h, _, calls = env
    monkeypatch.setattr(h, "_now", lambda: NOW + timedelta(microseconds=600_000))
    await h.handle_run_retract_credit(
        RunRetractCreditInput(org="o", namespace="n", since=NOW - timedelta(days=1))
    )
    assert calls[0]["until"] == NOW + timedelta(seconds=1)


async def test_a_since_inside_a_second_is_bound_from_the_start_of_that_second(env) -> None:
    """A credit time is a whole second: a `since` inside one is bound as that second, and
    the month pruning starts from it, so no bound is left for the driver to round."""
    h, _, calls = env
    start = NOW - timedelta(days=1)
    await h.handle_run_retract_credit(
        RunRetractCreditInput(org="o", namespace="n", since=start + timedelta(microseconds=500_000))
    )
    assert (calls[0]["since"], calls[0]["ts_from"]) == (start, start - h.RETRACT_CLOCK_SLACK)


async def test_the_longest_window_from_a_clock_behind_the_servers_passes(env) -> None:
    """`since` 30 days before the caller's now, sent from a clock a second behind the
    server's with `until` unset, is the longest window and is read to now; a minute past
    30 days answers 422."""
    h, _, calls = env
    since = NOW - timedelta(days=30, seconds=1)
    await h.handle_run_retract_credit(RunRetractCreditInput(org="o", namespace="n", since=since))
    assert (calls[0]["since"], calls[0]["until"]) == (since, NOW)
    with pytest.raises(ValidationError):
        await h.handle_run_retract_credit(
            RunRetractCreditInput(org="o", namespace="n", since=since - timedelta(minutes=1))
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"run_id": "r1", "since": NOW - timedelta(days=1)},
        {"run_id": "-"},
        {"since": NOW},
        {"since": NOW - timedelta(days=2), "until": NOW - timedelta(days=3)},
        {"since": NOW - timedelta(days=31)},
        {"run_id": "r1", "until": NOW},
        {"since": datetime(1, 1, 1), "until": datetime(1, 1, 2)},
        {"since": datetime(1969, 12, 31), "until": datetime(1970, 1, 5)},
        {"since": datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))},
    ],
    ids=[
        "neither",
        "both",
        "sentinel-run",
        "empty-window",
        "reversed",
        "over-30-days",
        "until-without-since",
        "year-one",
        "before-1970",
        "out-of-range-offset",
    ],
)
async def test_the_scope_is_one_run_or_one_bounded_window(env, body) -> None:
    h, _, calls = env
    with pytest.raises(ValidationError):
        await h.handle_run_retract_credit(RunRetractCreditInput(org="o", namespace="n", **body))
    assert calls == []


def test_a_retried_compensation_names_the_same_block() -> None:
    """The dedup token names the groups the insert cancels with their row counts: a retry
    of the same read lands once, and a read taken after a label landed in a group that
    a first compensation brought to zero gets its own token for the same net."""
    group = {
        "mid": "m1",
        "event_type": "used",
        "net": 2,
        "n": 1,
        "run_id": "r1",
        "actor": "user:alice",
        "agent": "bot",
        "consumer": "c",
        "credited_at": STARTED,
    }
    (row,) = usage_credit.compensating_rows("o", "n", [group], now=NOW)
    assert row["event_count"] == -2 and row["credited_at"] == STARTED and "n" not in row
    token = usage_credit.compensation_token("o", "n", [group])
    assert usage_credit.compensation_token("o", "n", [dict(group)]) == token
    assert usage_credit.compensation_token("o", "n", [{**group, "net": 1}]) != token
    # +2, its -2, then +2 more under the same keys: the net is 2 again, over 3 rows.
    assert usage_credit.compensation_token("o", "n", [{**group, "n": 3}]) != token
    # A namespace restored from another's snapshot keeps its memory ids.
    assert usage_credit.compensation_token("o", "restored", [group]) != token


async def test_the_compensation_is_a_committed_insert_under_its_token() -> None:
    ch = _FakeCH()
    rows = [{"memory_id": "m1", "event_type": "used", "event_count": -1, "ts": NOW}]
    await usage_credit.insert_compensation(rows, token="usage.retract:t", ch=ch)
    ((table, inserted, settings),) = ch.inserted
    assert table == "loom.memory_usage_events" and inserted == rows
    assert settings["async_insert"] == 0
    assert settings["insert_deduplication_token"] == "usage.retract:t"
    assert ch.required == {"run_id", "actor", "credited_at"}


@pytest.mark.parametrize("held", [True, False], ids=["claimed", "busy"])
async def test_a_retraction_holds_its_namespaces_claim_or_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """The read and the insert run under the namespace's claim; a call that cannot take
    it answers 503 before reading anything."""
    from contextlib import asynccontextmanager

    from server.core import lease_writes, leases, rmt_carry
    from server.memory.app import run_feedback

    names: list[str] = []
    claims: list[dict[str, Any]] = []

    @asynccontextmanager
    async def holding(name: str, **kw: Any):
        names.append(name)
        claims.append(kw)
        yield held

    monkeypatch.setattr(leases, "holding", holding)
    ch = _FakeCH()
    group = {
        "mid": "m1",
        "event_type": "used",
        "net": 1,
        "run_id": "r1",
        "actor": "user:alice",
        "agent": "bot",
        "consumer": "",
        "credited_at": STARTED,
        "n": 1,
    }
    ch.all = [[group]]
    retract = run_feedback.retract_credit(
        "o", "n", ts_from=STARTED, run_id="r1", dry_run=False, limit=10, ch=ch
    )
    if held:
        assert (await retract).events_written == 1
        assert [r["event_count"] for _, rows, _ in ch.inserted for r in rows] == [-1]
    else:
        with pytest.raises(OverloadedError) as busy:
            await retract
        # An erasure step holds the same claim while its mutation runs.
        assert busy.value.message == (
            "another credit retraction or an erasure holds this namespace's claim; retry"
        )
        assert ch.inserted == [] and ch.all == [[group]]
    assert names == ["run.retract_credit/o/n"]
    (claim,) = claims
    assert claim["settle_writes"] is True
    assert claim["ttl_s"] == lease_writes.lease_ttl_s(rmt_carry.send_bound_s())


def _one_group() -> dict[str, Any]:
    return {
        "mid": "m1",
        "event_type": "used",
        "net": 1,
        "run_id": "r1",
        "actor": "user:alice",
        "agent": "bot",
        "consumer": "",
        "credited_at": STARTED,
        "n": 1,
    }


@pytest.mark.parametrize(
    ("pending", "refusal"),
    [
        (1, "a mutation of the usage events is still running; retry"),
        (0, None),
        (None, "could not read the mutation queue; retry"),
    ],
    ids=["running", "done", "unreadable"],
)
async def test_a_retraction_waits_out_a_mutation_of_the_usage_events(
    monkeypatch: pytest.MonkeyPatch, pending: int | None, refusal: str | None
) -> None:
    """Under its claim and before its read, a retraction asks whether a mutation of
    `loom.memory_usage_events` is still running (an erasure step's that outlived its
    claim): one running, or a queue it cannot read, answers 503 with Retry-After and a
    message that says which, and reads and writes nothing; once none runs, it reads and
    cancels."""
    from contextlib import asynccontextmanager

    from server.core import leases
    from server.core.errors import BackendUnavailableError
    from server.memory.app import run_feedback

    @asynccontextmanager
    async def holding(name: str, **kw: Any):
        yield True

    asked: list[dict[str, Any]] = []

    class _CH(_FakeCH):
        async def query_one(self, sql, params=None):
            assert "system.mutations" in sql
            asked.append(params)
            if pending is None:
                raise RuntimeError("Code: 210. Connection refused")
            return {"n": pending}

    monkeypatch.setattr(leases, "holding", holding)
    ch = _CH()
    ch.all = [[_one_group()]]
    retract = run_feedback.retract_credit(
        "o", "n", ts_from=STARTED, run_id="r1", dry_run=False, limit=10, ch=ch
    )
    if refusal is None:
        assert (await retract).events_written == 1
        assert [r["event_count"] for _, rows, _ in ch.inserted for r in rows] == [-1]
    else:
        with pytest.raises(BackendUnavailableError) as e:
            await retract
        assert (e.value.message, e.value.headers()) == (refusal, {"Retry-After": "5"})
        assert ch.inserted == [] and ch.all == [[_one_group()]]
    assert asked == [{"db": "loom", "name": "memory_usage_events"}]


async def test_a_dry_run_reads_beside_a_running_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run writes nothing and takes no claim, so it never asks about mutations."""
    from server.memory.app import run_feedback

    class _CH(_FakeCH):
        async def query_one(self, sql, params=None):
            raise AssertionError("a dry run asked about mutations")

    ch = _CH()
    ch.all = [[_one_group()]]
    done = await run_feedback.retract_credit(
        "o", "n", ts_from=STARTED, run_id="r1", dry_run=True, limit=10, ch=ch
    )
    assert (done.used, done.events_written) == (1, 0)


async def test_the_read_is_sequential_and_a_windows_is_caller_shaped() -> None:
    """Both forms read with sequential consistency, so a retry on another replica sees
    the compensations an earlier call committed; the window's read, whose breadth the
    caller sets, also runs under the caller-shaped caps, and the run's does not."""
    from server.core.ch import caller_shaped_var, sequential_reads_active

    seen: list[tuple[bool, bool]] = []

    class _CH(_FakeCH):
        async def query_all(self, sql, params=None):
            seen.append((sequential_reads_active(), caller_shaped_var.get()))
            return []

    await usage_credit.net_credit("o", "n", ts_from=STARTED, run_id="r1", limit=10, ch=_CH())
    await usage_credit.net_credit(
        "o", "n", ts_from=STARTED, since=STARTED, until=NOW, actors=["a"], limit=10, ch=_CH()
    )
    assert seen == [(True, False), (True, True)]


async def test_a_window_past_the_caps_answers_422_and_says_how_to_narrow_it() -> None:
    """A window whose read hits a caller-shaped cap is a 422 naming a later `since` or a
    shorter window, as the runs page says; the run form's read is not caller-shaped, so
    the same error is the server's."""
    from server.core.ch import _raise_if_caller_cap
    from server.memory.app import run_feedback

    cap = RuntimeError("Code: 158. DB::Exception: Limit for rows exceeded")

    class _CH(_FakeCH):
        async def query_all(self, sql, params=None):
            _raise_if_caller_cap(cap)  # as the client does with a cap's error
            raise cap

    with pytest.raises(ValidationError) as e:
        await run_feedback.retract_credit(
            "o",
            "n",
            ts_from=STARTED,
            since=STARTED,
            until=NOW,
            actors=["a"],
            dry_run=True,
            limit=10,
            ch=_CH(),
        )
    assert str(e.value).endswith("narrow it (a later since or a shorter window)")
    with pytest.raises(RuntimeError):
        await run_feedback.retract_credit(
            "o", "n", ts_from=STARTED, run_id="r1", dry_run=True, limit=10, ch=_CH()
        )


async def test_a_compensation_left_unanswered_keeps_the_claim_until_it_cannot_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call cancelled while its insert is unanswered keeps the namespace's claim past
    the cancellation: the next retraction cannot read the nets before that insert could
    still commit, and takes the claim once it cannot."""
    import asyncio

    from server.core import rmt_carry
    from server.memory.app import run_feedback
    from tests.unit.test_claim_write_settlement import Keeper

    keeper = Keeper(monkeypatch)
    group = {**_GROUP, "n": 1}

    class _CH(_FakeCH):
        cancel = True

        async def query_all(self, sql, params=None):
            return [group]

        async def insert(self, table, rows, settings=None, *, required_columns=frozenset()):
            keeper.send("compensation")  # the client noted the send under the claim
            if self.cancel:
                raise asyncio.CancelledError
            rmt_carry.note_ended("compensation")
            self.inserted.append((table, rows, settings))

    ch = _CH()

    def retract():
        return run_feedback.retract_credit(
            "o", "n", ts_from=STARTED, run_id="r1", dry_run=False, limit=10, ch=ch
        )

    with pytest.raises(asyncio.CancelledError):
        await retract()
    with pytest.raises(OverloadedError):
        await retract()
    ttl = keeper.keys["run.retract_credit/o/n"][0].ttl_s
    keeper.clock.advance(ttl + 1)
    ch.cancel = False
    assert (await retract()).events_written == 1
    assert keeper.keys == {}


async def test_this_processs_buffered_label_lands_before_the_read_or_it_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label still in this process's buffer lands before the retraction reads the nets.
    One that cannot land would keep counting after the retraction: the call answers 503
    before it reads or writes anything, and is safe to resend."""
    from contextlib import asynccontextmanager

    from server.core import leases
    from server.core.errors import BackendUnavailableError
    from server.memory.app import run_feedback
    from server.memory.store import usage

    steps: list[str] = []

    class _CH(_FakeCH):
        down = False

        async def insert(self, table, rows, settings=None, *, required_columns=frozenset()):
            if self.down:
                raise RuntimeError("ClickHouse did not answer")
            steps.append(f"insert {[r['event_count'] for r in rows]}")
            await super().insert(table, rows, settings, required_columns=required_columns)

        async def query_all(self, sql, params=None):
            steps.append("read")
            return []

    @asynccontextmanager
    async def holding(name: str, **_: Any):
        yield True

    ch = _CH()
    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    label = {"memory_id": "m1", "org": "o", "namespace": "n", "event_type": "used"}

    def retract():
        return run_feedback.retract_credit(
            "o", "n", ts_from=STARTED, run_id="r1", dry_run=False, limit=10, ch=ch
        )

    usage._reset_for_tests()
    try:
        await usage.record_usage_event(**label, run_id="r1", actor="user:alice", ch=ch)
        await retract()
        assert steps == ["insert [1]", "read"]
        await usage.record_usage_event(**label, run_id="r1", actor="user:alice", ch=ch)
        ch.down = True
        with pytest.raises(BackendUnavailableError):
            await retract()
        assert steps == ["insert [1]", "read"]
        ch.down = False  # the resend lands the label first, then reads
        await retract()
        assert steps[2:] == ["insert [1]", "read"]
    finally:
        usage._reset_for_tests()


async def test_a_spent_budget_still_waits_for_a_flush_loop_insert_already_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request whose reads before the label check spent the op's budget still waits the time
    a flush loop's insert already sending takes to answer: the label lands, then the
    retraction reads, and the call answers."""
    import asyncio
    import time
    from contextlib import asynccontextmanager

    from server.core import leases, request_work
    from server.memory.app import run_feedback
    from server.memory.store import usage

    steps: list[str] = []
    sending, answer = asyncio.Event(), asyncio.Event()

    class _CH(_FakeCH):
        async def insert(self, table, rows, settings=None, *, required_columns=frozenset()):
            sending.set()
            await answer.wait()
            steps.append(f"insert {[r['event_count'] for r in rows]}")
            await super().insert(table, rows, settings, required_columns=required_columns)

        async def query_all(self, sql, params=None):
            steps.append("read")
            return []

    @asynccontextmanager
    async def holding(name: str, **_: Any):
        yield True

    ch = _CH()
    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    label = {"memory_id": "m1", "org": "o", "namespace": "n", "event_type": "used"}
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(**label, run_id="r1", actor="user:alice", ch=ch)
        tick = asyncio.create_task(usage._flush_once(ch, background=True))
        await sending.wait()
        asyncio.get_running_loop().call_later(0.05, answer.set)
        spent = request_work.RequestWork(began=time.perf_counter() - 3600)
        with request_work.bind(spent):
            done = await run_feedback.retract_credit(
                "o", "n", ts_from=STARTED, run_id="r1", dry_run=False, limit=10, ch=ch
            )
        assert done.events_written == 0 and steps == ["insert [1]", "read"]
        await tick
    finally:
        usage._reset_for_tests()


# ---------------------------------------------------------------- the projection

# memory_usage_events as a process cached it before migration 120, and as it is live.
_BEFORE_120 = {
    "memory_id": "UUID",
    "org": "LowCardinality(String)",
    "namespace": "LowCardinality(String)",
    "event_type": "LowCardinality(String)",
    "event_count": "Int32",
    "ts": "DateTime",
    "agent": "LowCardinality(String)",
    "consumer": "LowCardinality(String)",
}
_LIVE = {
    **_BEFORE_120,
    "run_id": "String",
    "actor": "LowCardinality(String)",
    "credited_at": "DateTime",
}


class _Driver:
    """The driver under CHClient, holding the live table."""

    def __init__(self) -> None:
        self.committed: list[dict[str, Any]] = []

    async def query(self, sql, parameters=None, settings=None):
        assert sql.startswith("DESCRIBE TABLE ")
        return SimpleNamespace(column_names=["name", "type"], result_rows=list(_LIVE.items()))

    async def insert(self, table, data, *, column_names, column_type_names, settings):
        unknown = set(column_names) - _LIVE.keys()
        if unknown:
            raise RuntimeError(f"Code: 16. DB::Exception: No such column {sorted(unknown)[0]}")
        self.committed.extend(dict(zip(column_names, row, strict=True)) for row in data)


@pytest.fixture
def stale(monkeypatch: pytest.MonkeyPatch):
    """A CHClient whose cached column list predates migration 120: it inserted into the
    table before the migration ran under it."""
    from server.core import ch as ch_mod
    from server.memory.store import usage

    driver = _Driver()
    monkeypatch.setattr(ch_mod, "_COLUMN_TYPES", {usage_credit.TABLE: dict(_BEFORE_120)})
    monkeypatch.setattr(ch_mod, "_PROJECTION_WARNED", set())
    monkeypatch.setattr(ch_mod, "_INSERT_OBSERVERS", [])
    monkeypatch.setattr(ch_mod.CHClient, "client", property(lambda self: driver))

    async def table_present(*args, **kwargs):
        pass

    monkeypatch.setattr(ch_mod, "guard_pending_schema", table_present)
    usage._reset_for_tests()
    yield driver, ch_mod.CHClient()
    usage._reset_for_tests()


_GROUP = {
    "mid": "6b47c9b7-0000-0000-0000-0000000000a1",
    "event_type": "used",
    "net": 2,
    "run_id": "r1",
    "actor": "human:alice",
    "agent": "bot",
    "consumer": "c",
    "credited_at": STARTED,
}


async def test_a_stale_column_list_never_drops_a_compensations_provenance(stale) -> None:
    driver, client = stale
    rows = usage_credit.compensating_rows("o", "n", [_GROUP], now=NOW)
    await usage_credit.insert_compensation(
        rows, token=usage_credit.compensation_token("o", "n", [_GROUP]), ch=client
    )
    ((row),) = driver.committed
    # The client marks the naive credit time UTC on its way to the driver.
    assert (row["event_count"], row["run_id"], row["actor"], row["credited_at"]) == (
        -2,
        "r1",
        "human:alice",
        STARTED.replace(tzinfo=UTC),
    )


async def test_a_stale_column_list_keeps_a_labels_stamps_and_projects_server_events(stale) -> None:
    from server.memory.store import usage

    driver, client = stale
    event = {
        "memory_id": _GROUP["mid"],
        "org": "o",
        "namespace": "n",
        "event_count": 1,
        "agent": "bot",
        "consumer": "c",
        "ts": NOW,
    }
    usage._USAGE_BUFFER.extend(
        [
            {**event, "event_type": "recall", "run_id": "", "actor": ""},
            {**event, "event_type": "used", "run_id": "r1", "actor": "human:alice"},
        ]
    )
    await usage._flush_once(client, background=False)
    by_kind = {r["event_type"]: r for r in driver.committed}
    # The server's event is projected onto the cached list, as before the label columns.
    assert set(by_kind["recall"]) == set(_BEFORE_120)
    assert (by_kind["used"]["run_id"], by_kind["used"]["actor"]) == ("r1", "human:alice")
    assert usage._USAGE_BUFFER == []


# ---------------------------------------------------------------- the labels


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch):
    import server.core.ch as ch_mod
    from server.memory import store as memory_repo
    from server.memory.app import ops, run_feedback

    fake = _FakeCH()
    events: list[dict[str, Any]] = []

    async def record(**kw):
        events.append(kw)

    async def get_by_id(memory_id, **kw):
        return SimpleNamespace(memory_id=memory_id, namespace="n", evidence_count=1)

    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    monkeypatch.setattr(ops, "label_actor", lambda: "sa:review-bot")
    monkeypatch.setattr(run_feedback, "label_actor", lambda: "sa:review-bot")
    return fake, events


async def test_memory_outcome_labels_name_the_bound_run_and_the_principal(labels) -> None:
    from server.memory.app.ops import handle_memory_outcome
    from server.observability.run_context import reset_ledger_run, set_ledger_run

    fake, events = labels
    fake.one.append({"evidence_count": 2})
    token = set_ledger_run("mcp-run")
    try:
        await handle_memory_outcome(
            MemoryOutcomeInput(org="o", namespace="n", memory_id="id-a", outcome="positive")
        )
    finally:
        reset_ledger_run(token)
    assert [(e["event_type"], e["run_id"], e["actor"]) for e in events] == [
        ("evidence", "mcp-run", "sa:review-bot")
    ]


async def test_memory_outcome_run_labels_name_the_run_they_grade(labels) -> None:
    from server.memory.app.ops import handle_memory_outcome_run

    fake, events = labels
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1"}])
    await handle_memory_outcome_run(
        MemoryOutcomeRunInput(
            org="o", namespace="n", outcome="used", memory_keys=["k1"], run_id="r9"
        )
    )
    assert [(e["event_type"], e["run_id"], e["actor"]) for e in events] == [
        ("used", "r9", "sa:review-bot")
    ]


def _run_row() -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "run_id": "r1",
        "goal": "review a PR",
        "user_request": "",
        "expected_outcome": "",
        "environment": "",
        "model": "",
        "consumer": "",
        "status": "active",
        "started_at": STARTED,
        "completed_at": None,
        "duration_ms": 0,
        "final_response": "",
        "confidence": 0.0,
        "memories_used": [],
        "memories_written": [],
        "metadata": "{}",
    }


_IDS = {"shown": "id-a", "also-shown": "id-b", "capped": "id-c"}


async def _complete(labels, monkeypatch: pytest.MonkeyPatch, **body: Any) -> Any:
    """run.complete over a fake store; the key lookup records the keys it was asked."""
    from server.tasks.app import run as h
    from server.tasks.store import runs as runs_store

    fake, _ = labels
    fake.one.append(_run_row())
    asked: list[list[str]] = []

    async def live_memories_by_key(ch, org, namespace, keys, *, scope):
        asked.append(list(keys))
        return [{"memory_id": _IDS[k], "memory_key": k} for k in keys if k in _IDS]

    monkeypatch.setattr(runs_store, "live_memories_by_key", live_memories_by_key)
    with patch.object(h, "get_client", return_value=fake):
        out = await h.handle_run_complete(
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed", **body)
        )
    return out, asked


async def test_run_complete_labels_name_the_run_and_the_principal(labels, monkeypatch) -> None:
    _, events = labels
    out, _ = await _complete(labels, monkeypatch, memories_used=["shown", "also-shown"])
    assert out.used_applied == 2 and out.undelivered == 0
    assert {(e["event_type"], e["run_id"], e["actor"]) for e in events} == {
        ("used", "r1", "sa:review-bot"),
        ("evidence", "r1", "sa:review-bot"),
    }


async def test_run_complete_credits_only_what_was_delivered(labels, monkeypatch) -> None:
    """A prompt cap kept `capped` from the model: the agent cannot have relied on it."""
    fake, events = labels
    out, asked = await _complete(
        labels,
        monkeypatch,
        memories_used=["shown", "capped", "also-shown"],
        memories_delivered=["shown", "also-shown", "unused"],
    )
    assert (out.used_applied, out.evidence_applied, out.undelivered) == (2, 2, 1)
    assert asked == [["shown", "also-shown"]]
    assert {e["memory_id"] for e in events} == {"id-a", "id-b"}
    (_, rows, _) = fake.inserted[-1]
    assert rows[0]["memories_used"] == ["shown", "also-shown"]


async def test_an_empty_delivered_list_credits_nothing(labels, monkeypatch) -> None:
    _, events = labels
    out, asked = await _complete(
        labels, monkeypatch, memories_used=["shown"], memories_delivered=[]
    )
    assert (out.used_applied, out.undelivered) == (0, 1) and events == [] and asked == []


# ---------------------------------------------------------------- the Python SDK


@pytest.fixture
async def agent():
    from loom import Agent

    a = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return {"run_id": "r1"}

    a.transport.post = fake_post  # type: ignore[method-assign]
    yield a, sent
    await a.close()


async def test_the_sdk_retracts_a_run_or_a_window(agent) -> None:
    a, sent = agent
    await a.run.retract_credit("r1")
    await a.run.retract_credit(since=STARTED, until="2026-03-01T00:00:00Z", dry_run=True)
    assert sent == [
        (
            "/v1/run.retract_credit",
            {"org": "o", "namespace": "n", "run_id": "r1", "dry_run": False},
        ),
        (
            "/v1/run.retract_credit",
            {
                "org": "o",
                "namespace": "n",
                "run_id": "",
                "dry_run": True,
                "since": STARTED.isoformat(),
                "until": "2026-03-01T00:00:00Z",
            },
        ),
    ]


async def test_a_server_without_delivered_credits_what_the_scope_delivered(agent) -> None:
    """A server that predates `memories_delivered` (build N-1) credits every
    `memories_used` key: the scope sends only the used keys it delivered, as
    `memories_used` alone, and counts the rest itself."""
    a, sent = agent
    async with a.run.scope(goal="g") as bounded:
        bounded.used("shown", "capped")
        bounded.delivered("shown")
    async with a.run.scope(goal="g") as run:
        run.used("shown")
    completes = [p for path, p in sent if path == "/v1/run.complete"]
    assert completes[0]["memories_used"] == ["shown"]
    assert bounded.completed is not None and bounded.completed["undelivered"] == 1
    assert completes[1]["memories_used"] == ["shown"]
    assert all("memories_delivered" not in c for c in completes)


async def test_the_keys_an_answer_cited_count_as_delivered(agent) -> None:
    """memory.ask's cited keys were in front of the model, so a scope that bounds its
    credit with `delivered()` still credits them, whichever came first."""
    from loom.run import credit_answer

    a, sent = agent
    cited = {"source": "synthesized", "memory_keys": ["cited"]}
    async with a.run.scope(goal="g") as run:
        credit_answer(cited)
        run.delivered("shown")
    async with a.run.scope(goal="g") as run:
        run.delivered("shown")
        credit_answer(cited)
    async with a.run.scope(goal="g"):
        credit_answer(cited)
    completes = [p for path, p in sent if path == "/v1/run.complete"]
    assert all(c["memories_used"] == ["cited"] for c in completes)


async def test_a_scope_that_delivered_more_than_complete_takes_still_closes(agent) -> None:
    """run.complete takes at most 500 keys in each list; the scope sends only the used
    keys among those it delivered."""
    from server.tasks.api.models_run import RunCompleteInput

    a, sent = agent
    async with a.run.scope(goal="g") as run:
        run.delivered(*(f"k{i}" for i in range(600)))
        run.used("k7", "never-shown", "k599")
    (complete,) = [p for path, p in sent if path == "/v1/run.complete"]
    assert complete["memories_used"] == ["k7", "k599"]
    assert "memories_delivered" not in complete
    RunCompleteInput.model_validate(complete)


async def test_every_answers_cited_keys_are_used_once(agent) -> None:
    from loom.run import credit_answer

    a, sent = agent
    async with a.run.scope(goal="g") as run:
        credit_answer({"source": "synthesized", "memory_keys": ["a", "b"]})
        run.used("x")
        credit_answer({"source": "synthesized", "memory_keys": ["b", "c"]})
    (complete,) = [p for path, p in sent if path == "/v1/run.complete"]
    assert complete["memories_used"] == ["a", "b", "x", "c"]
