"""The statements of the upgrades page that list rows a proposed write may have stored
as active, run as the page holds them.

Memory rows are written straight into `loom.memory` (the history view copies each into
`loom.memory_versions`) and request events into `loom.agent_events`, so the rows listed are
exactly the ones written here. Every run is read-only (`readonly = 1`). The last test sends
the page's check of a build to the running server and reads the event it leaves.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from tests.integration._documented_sql import read_only_statements
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

PAGE = "operations/upgrades.md"
HEADING = "Proposals stored as active rows"

# A build that stores a proposal of the affected kinds as an active row, and one that
# holds every proposal for review.
UNHELD, HELD = "a1b2c3d", "e4f5a6b"
RELEASE_BOT, IMPORTER, NOTES_BOT = "release-bot", "importer", "notes-bot"
# A principal that writes under another agent's identity and holds no proposed version.
OPERATOR = "user:operator"
CONTRAST = "session_contrast"


def _utc(at: datetime) -> str:
    """`at` as an operator binds it: UTC text with milliseconds."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass
class _Store:
    """Rows of one org, written through `ch`. `start` lies days in the past, so every
    time a test names is one the tables accept and a month boundary changes nothing the
    statements read."""

    ch: Any
    org: str
    start: datetime
    written: int = 0
    _created: dict[str, datetime] = field(default_factory=dict)
    _stamp: int = field(default_factory=time.time_ns)

    def at(self, minutes: float) -> datetime:
        return self.start + timedelta(minutes=minutes)

    def memory_id(self, ns: str, agent: str, key: str) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.org}/{ns}/{agent}/{key}"))

    def version(
        self,
        ns: str,
        key: str,
        *,
        memory_type: str = "semantic",
        sensitivity: str = "",
        status: str = "active",
        writer: str = RELEASE_BOT,
        written_at: float = 0,
        tombstoned: bool = False,
        pinned: int = 0,
        actor: str | None = None,
    ) -> str:
        """One version of `key` under `writer`'s identity; returns the row's id. Versions
        of a key share `created_at` (the n-th key written is n seconds after `start`) and
        rise in `version` in the order written. `actor` is the principal that wrote the
        version, the writer's own process unless named."""
        mid = self.memory_id(ns, writer, key)
        if mid not in self._created:
            self._created[mid] = self.start + timedelta(seconds=len(self._created))
        self.written += 1
        value = f"{key}: text {self.written}"
        row = {
            "org": self.org,
            "namespace": ns,
            "agent": writer,
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_id": mid,
            "memory_type": memory_type,
            "sensitivity": sensitivity,
            "value": value,
            "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "version": self._stamp + self.written,
            "status": status,
            "pinned": pinned,
            "tombstoned_at": self.at(written_at) if tombstoned else None,
            "created_at": self._created[mid],
            "updated_at": self.at(written_at),
            "actor": actor or f"process:{writer}",
            "source_class": "asserted",
        }
        self.ch.insert("loom.memory", [list(row.values())], column_names=list(row))
        return mid

    def event(
        self,
        ns: str,
        operation: str,
        memory_id: str,
        build: str,
        minutes: float,
        *,
        writer: str = RELEASE_BOT,
    ) -> datetime:
        """One successful request event that names `memory_id` as the row it answered."""
        ts = self.at(minutes)
        row = {
            "ts": ts,
            "org": self.org,
            "namespace": ns,
            "agent": writer,
            "user_id": "-",
            "session_id": "-",
            "operation": operation,
            "request_id": uuid.uuid4().hex,
            "latency_ms": 5,
            "success": True,
            "kind": "request",
            "args": {"out_memory_id": memory_id},
            "build_commit": build,
        }
        self.ch.insert("loom.agent_events", [list(row.values())], column_names=list(row))
        return ts


def _store(ch: Any, org: str) -> _Store:
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=3)
    return _Store(ch, org, start)


def _run(ch: Any, statement: str, **parameters: Any) -> Any:
    """The answer of a page's statement, run read-only; its times are UTC without a zone."""
    return ch.query(statement, parameters=parameters, settings={"readonly": 1}, query_tz="UTC")


def _answered(at: datetime) -> datetime:
    """`at` as `_run` answers it."""
    return at.astimezone(UTC).replace(tzinfo=None)


_LISTED = (
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_id",
    "memory_type",
    "sensitivity",
    "actor",
)


def _candidates(result: Any) -> list[tuple[Any, ...]]:
    """The listed rows without their two times, in the order the statement answers."""
    assert result.column_names == (*_LISTED, "created_at", "updated_at")
    return [tuple(row[: len(_LISTED)]) for row in result.result_rows]


def _listed(
    store: _Store,
    ns: str,
    key: str,
    memory_type: str,
    sensitivity: str = "",
    writer: str = RELEASE_BOT,
    actor: str | None = None,
) -> tuple[Any, ...]:
    mid = store.memory_id(ns, writer, key)
    return (writer, "-", "-", key, mid, memory_type, sensitivity, actor or f"process:{writer}")


def _facts(store: _Store, ns: str) -> datetime:
    """The namespace of the first two tests: `UNHELD` served writes until minute 100,
    `HELD` from minute 200; an event that records no build lies on either side of minute
    150. Returns the time of the oldest event."""

    def written(key: str, operation: str, build: str, minutes: float, **row: Any) -> datetime:
        mid = store.version(ns, key, written_at=minutes, **row)
        return store.event(
            ns, operation, mid, build, minutes, writer=row.get("writer", RELEASE_BOT)
        )

    # Listed: the affected kinds, served, written by a build that holds no such proposal.
    oldest = written("profile/language", "memory.set", UNHELD, 1, memory_type="profile")
    written("log/outage", "memory.pin", UNHELD, 2, memory_type="episodic", pinned=1)
    written("door_code", "memory.set", UNHELD, 3, sensitivity="high")
    written("profile/units", "memory.set", "", 100, memory_type="profile")
    # Not listed. A held proposal, which also makes the writer one that proposes.
    written("deploy_window", "memory.set", UNHELD, 4, status="proposed")
    written("profile/timezone", "memory.set", HELD, 200, memory_type="profile", status="proposed")
    # A plain write of a build that holds every proposal, with and without a recorded build.
    written("profile/editor", "memory.set", HELD, 201, memory_type="profile")
    written("profile/shell", "memory.set", "", 202, memory_type="profile")
    # A kind every build holds for review when proposed, and a tombstoned row.
    written("standup_time", "memory.set", UNHELD, 5)
    written("profile/retired", "memory.set", UNHELD, 6, memory_type="profile", tombstoned=True)
    # A read by `UNHELD` names the row; its write is `HELD`'s.
    written("profile/read", "memory.set", HELD, 203, memory_type="profile")
    store.event(ns, "memory.get", store.memory_id(ns, RELEASE_BOT, "profile/read"), UNHELD, 7)
    # Listed only for every writer: these two hold no proposed version.
    written("log/import", "memory.set", UNHELD, 8, memory_type="episodic", writer=IMPORTER)
    written("log/notes", "memory.set", UNHELD, 9, memory_type="episodic", writer=NOTES_BOT)
    return oldest


def test_the_procedure_lists_the_defective_shape_rows_and_no_held_proposal(ch_client: Any) -> None:
    """The second statement lists the served rows of the affected kinds that a write of a
    build without the review hold created, and no held proposal, plain write of a build
    with the hold, row of another kind, tombstoned row or other scope's row. A writer that
    holds no proposed version is listed only with `any_writer = 1`."""
    store = _store(ch_client, unique_org("stored-active"))
    other_org = _store(ch_client, unique_org("stored-active"))
    _facts(store, "facts")
    for elsewhere, ns in ((store, "other"), (other_org, "facts")):
        mid = elsewhere.version(ns, "profile/language", memory_type="profile", written_at=1)
        elsewhere.event(ns, "memory.set", mid, UNHELD, 1)
    statement = read_only_statements(PAGE, HEADING)[1]
    bound = {"org": store.org, "ns": "facts", "fixed_since": _utc(store.at(150))}

    by_proposers = _candidates(
        _run(ch_client, statement, **bound, fixed_builds=[HELD], any_writer=0)
    )
    defective = [
        _listed(store, "facts", "profile/language", "profile"),
        _listed(store, "facts", "log/outage", "episodic"),
        _listed(store, "facts", "door_code", "semantic", "high"),
        _listed(store, "facts", "profile/units", "profile"),
    ]
    assert by_proposers == defective

    by_anyone = _candidates(_run(ch_client, statement, **bound, fixed_builds=[HELD], any_writer=1))
    assert by_anyone == [
        *defective,
        _listed(store, "facts", "log/import", "episodic", writer=IMPORTER),
        _listed(store, "facts", "log/notes", "episodic", writer=NOTES_BOT),
    ]

    # No build named as holding every proposal: every recorded build's writes are listed.
    unsorted = _candidates(_run(ch_client, statement, **bound, fixed_builds=[], any_writer=0))
    assert unsorted == [
        *defective,
        _listed(store, "facts", "profile/editor", "profile"),
        _listed(store, "facts", "profile/read", "profile"),
    ]

    # The other scopes' rows are stored, and each scope answers its own alone.
    for elsewhere, ns in ((store, "other"), (other_org, "facts")):
        scope = {**bound, "org": elsewhere.org, "ns": ns}
        assert _candidates(
            _run(ch_client, statement, **scope, fixed_builds=[HELD], any_writer=1)
        ) == [_listed(elsewhere, ns, "profile/language", "profile")]


def test_the_oldest_event_read_answers_the_oldest_event(ch_client: Any) -> None:
    """The first statement answers one row a build with its event count, oldest first, and
    the first row's `first_event` is the oldest event the namespace holds."""
    store = _store(ch_client, unique_org("stored-active"))
    oldest = _facts(store, "facts")
    statement = read_only_statements(PAGE, HEADING)[0]

    result = _run(ch_client, statement, org=store.org, ns="facts")
    assert result.column_names == ("build_commit", "first_event", "last_event", "events")
    assert [(build, first, events) for build, first, _last, events in result.result_rows] == [
        (UNHELD, _answered(oldest), 9),
        ("", _answered(store.at(100)), 2),
        (HELD, _answered(store.at(200)), 3),
    ]
    assert result.result_rows[0][2] == _answered(store.at(9))

    assert _run(ch_client, statement, org=unique_org("stored-active"), ns="facts").result_rows == []


def test_the_form_by_time_and_writer_lists_the_rows_when_the_events_are_gone(
    ch_client: Any,
) -> None:
    """With no event at all the second statement lists nothing, and the third lists the
    served rows of the affected kinds that hold a version written in the period: a row
    pinned since and a row the server's own proposing step wrote included, a later row, a
    held proposal and a row put back under review left out. A row that a principal with
    no proposed version pinned since is listed only with `any_writer = 1`."""
    store = _store(ch_client, unique_org("stored-active"))
    ns, since, until = "archive", 60, 120
    inside, after = 90, 180
    store.version(ns, "profile/language", memory_type="profile", written_at=inside)
    store.version(ns, "door_code", sensitivity="high", written_at=inside)
    # The server's own step: it holds a proposal of a kind every build held, and a `high`
    # row stored active.
    store.version(
        ns,
        "reflection/held",
        memory_type="reflection",
        status="proposed",
        writer=CONTRAST,
        written_at=inside,
    )
    store.version(
        ns,
        "reflection/contrast",
        memory_type="reflection",
        sensitivity="high",
        writer=CONTRAST,
        written_at=inside,
    )
    # Written in the period and pinned after it: the head is newer than the period.
    store.version(ns, "profile/pinned", memory_type="profile", written_at=inside)
    store.version(ns, "profile/pinned", memory_type="profile", written_at=after, pinned=1)
    # Written in the period by a writer that proposes, pinned after it by a principal that
    # holds no proposed version: the head carries the principal that pinned.
    store.version(ns, "profile/repinned", memory_type="profile", written_at=inside)
    store.version(
        ns, "profile/repinned", memory_type="profile", written_at=after, pinned=1, actor=OPERATOR
    )
    # Not listed.
    store.version(ns, "profile/later", memory_type="profile", written_at=after)
    store.version(ns, "deploy_window", status="proposed", written_at=inside)
    store.version(ns, "profile/reproposed", memory_type="profile", written_at=inside)
    store.version(
        ns, "profile/reproposed", memory_type="profile", status="rejected", written_at=after
    )
    store.version(
        ns, "profile/reproposed", memory_type="profile", status="proposed", written_at=after + 1
    )
    store.version(ns, "log/import", memory_type="episodic", writer=IMPORTER, written_at=inside)
    by_events, by_period = read_only_statements(PAGE, HEADING)[1:]

    no_event = _run(
        ch_client,
        by_events,
        org=store.org,
        ns=ns,
        fixed_builds=[],
        fixed_since=_utc(store.at(after)),
        any_writer=1,
    )
    assert no_event.result_rows == []

    bound = {
        "org": store.org,
        "ns": ns,
        "since": _utc(store.at(since))[:19],
        "until": _utc(store.at(until))[:19],
    }
    in_period = [
        _listed(store, ns, "profile/language", "profile"),
        _listed(store, ns, "door_code", "semantic", "high"),
        _listed(store, ns, "reflection/contrast", "reflection", "high", writer=CONTRAST),
        _listed(store, ns, "profile/pinned", "profile"),
    ]
    assert _candidates(_run(ch_client, by_period, **bound, any_writer=0)) == in_period
    assert _candidates(_run(ch_client, by_period, **bound, any_writer=1)) == [
        *in_period,
        _listed(store, ns, "profile/repinned", "profile", actor=OPERATOR),
        _listed(store, ns, "log/import", "episodic", writer=IMPORTER),
    ]


def test_a_real_write_event_carries_what_the_procedure_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The page's check of a build, sent to the running server: this build holds the probe
    for review, and the request's event names the row it wrote and the serving build,
    which are what the second statement reads."""
    org = unique_org("stored-active")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"])
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        health = c.get("/v1/health").json()
        r = c.post(
            "/v1/memory.set",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "org": org,
                "namespace": "scratch",
                "agent": RELEASE_BOT,
                "memory_key": "review-probe",
                "memory_type": "episodic",
                "value": "probe",
                "proposed": True,
            },
        )
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["status"] == "proposed"

    def event() -> list[tuple[Any, ...]]:
        return ch_client.query(
            "SELECT operation, success, args['out_memory_id'], build_commit "
            "FROM loom.agent_events WHERE org = {org:String} AND namespace = 'scratch' "
            "AND operation = 'memory.set'",
            parameters={"org": org},
        ).result_rows

    (written,) = wait_until(event, max_wait=30.0, description="the write's request event")
    serving = "" if health["build_commit"] == "unknown" else health["build_commit"]
    assert written == ("memory.set", True, answer["memory_id"], serving)
