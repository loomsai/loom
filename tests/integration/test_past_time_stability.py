"""The answers for another time do not move when the store does: twenty fixed
questions are answered, an event happens, and they are answered again.

The questions read the worked example and two scenarios, written through public ops
and read one settle window later. Answers are compared as JSON without request ids
and timings; an answer may change only together with its coverage block.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios import SCENARIOS, oracle, u01_employer, u10_what_changed
from tests.integration.past_time_scenarios._harness import (
    AGENT,
    Place,
    Store,
    covered,
    gap_reasons,
    insert_version,
    register_aged,
    said,
    stable,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("ch_target_required")]

DESK = Place("stable-desk", "stable")
EMPLOYER = Place("stable-employer", "stable")
CHANGES = Place("stable-changes", "stable")
ROLLED = Place("stable-rollback", "stable")
RETAINED = "stable-retained"
OLD = "the survey chart is dated in the old style"
# The tables a merge rewrites: the heads, the history, the vectors and the chunks.
MERGED = (
    "loom.memory",
    "loom.memory_versions",
    "loom.memory_embeddings",
    "loom.chunks",
    "loom.chunk_vectors",
)
# What a read by key says a key held, apart from what happened to the key since.
HELD = ("found", "verdict", "value", "version", "recorded_at", "coverage")
ROOT = Path(__file__).resolve().parents[2]
# The model the worked example's vectors are filed under while they are set aside: no
# embedder has this name, so no search reads them.
ASIDE = "past-time-set-aside"
SEARCHES = ("search first", "search corrected")


@dataclass
class Asked:
    """The store, the twenty questions, and the instants the events read."""

    store: Store
    questions: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    # A record time after every write of the fixture.
    written: datetime = datetime.min
    kept_first: datetime = datetime.min
    kept_second: datetime = datetime.min
    old_at: datetime = datetime.min

    def ask(self, name: str, op: str, **body: Any) -> None:
        assert name not in self.questions, name
        self.questions[name] = (op, body)

    async def answers(self, base_url: str = "") -> dict[str, Any]:
        store = Store(base_url, self.store.org) if base_url else self.store
        out = {}
        for name, (op, body) in self.questions.items():
            out[name] = _fixed(await store.ok(op, **body))
        return out


def _fixed(answer: dict[str, Any]) -> dict[str, Any]:
    """The answer without what differs between two requests for it: request ids,
    timings, and the record time a read that names none is answered at."""
    out = stable(answer)
    block = covered(out)
    if block.get("record_defaulted"):
        out["coverage"] = {k: v for k, v in block.items() if k not in ("known_as_of", "summary")}
    return dict(out)


def _questions(
    asked: Asked, desk: dict[str, Any], job: dict[str, Any], window: dict[str, Any]
) -> None:
    store = asked.store
    for name, key, as_of, record, _ in oracle.ROWS:
        place = oracle.place_of(DESK, key)
        when = store.instants(as_of, desk[record])
        asked.ask(f"desk {name}", "memory.get", **store.key(place, key), **when)
    scope, employer = store.scope(DESK), store.key(EMPLOYER, u01_employer.KEY)
    asked.ask("list first", "memory.list", **scope, known_as_of=desk["set"])
    asked.ask("list corrected", "memory.list", **scope, **store.instants(-14, desk["amend"]))
    asked.ask("search first", "memory.search", **scope, query=oracle.A, known_as_of=desk["set"])
    asked.ask(
        "search corrected",
        "memory.search",
        **scope,
        query=oracle.B,
        **store.instants(-14, desk["amend"]),
    )
    asked.ask("job first", "memory.get", **employer, known_as_of=job["k_a"])
    asked.ask("job changed", "memory.get", **employer, **store.instants(-50, job["k_b"]))
    asked.ask("job corrected", "memory.get", **employer, **store.instants(-200, job["k_c"]))
    asked.ask(
        "job in bulk",
        "memory.bulk_get",
        **store.scope(EMPLOYER),
        memory_keys=[u01_employer.KEY],
        **store.instants(-200, job["k_c"]),
    )
    records = {"namespace": EMPLOYER.namespace, "schema_name": u01_employer.SCHEMA}
    for name, days in (("record early", -200), ("record late", -50)):
        asked.ask(name, "memory.record.query", **records, **store.instants(days, asked.written))
    asked.ask("graph early", "facts.list", namespace=EMPLOYER.namespace, as_of=store.at(-200))
    changed = {"namespace": CHANGES.namespace, "since": window["since"], "until": window["until"]}
    asked.ask("changes", "memory.changes", **changed)
    for key in (u10_what_changed.DELETED, u10_what_changed.ADDED):
        asked.ask(
            f"changes {key}", "memory.get", **store.key(CHANGES, key), known_as_of=window["since"]
        )
    assert len(asked.questions) == 20, len(asked.questions)


@pytest_asyncio.fixture(scope="module")
async def asked(control_plane_url: str, ch_client_module: Any) -> AsyncIterator[Asked]:
    store = Store(control_plane_url, unique_org("past-stable"))
    out = Asked(store)
    desk, job, window = await asyncio.gather(
        oracle.write(store, DESK),
        SCENARIOS["U01"].write(store, EMPLOYER, ()),
        SCENARIOS["U10"].write(store, CHANGES, ()),
    )
    first = await store.set(ROLLED, "kept", "the lock opens at dawn")
    second = await store.set(ROLLED, "kept", "the lock opens at noon")
    await store.set(ROLLED, "added", "the weir is closed in winter")
    out.kept_first, out.kept_second = first["recorded_at"], second["recorded_at"]
    # The one direct write: no public op writes a key older than a day.
    out.old_at = store.t0 - timedelta(days=60)
    scope = {"org": store.org, "namespace": RETAINED, "agent": AGENT}
    insert_version(ch_client_module, scope, "chart", OLD, out.old_at)
    out.written = datetime.now(UTC)
    _questions(out, desk, job, window)
    await store.settle(DESK)
    yield out


@pytest.fixture(scope="module")
def ch_client_module() -> Any:
    from tests.integration._resources import ch_client_from_env

    client = ch_client_from_env()
    yield client
    client.close()


def _merge(client: Any) -> None:
    for table in MERGED:
        client.command(f"OPTIMIZE TABLE {table} FINAL")


async def _after_merge(asked: Asked, client: Any) -> None:
    """Every part is merged into one: no answer may rest on which part held a row."""
    _merge(client)


async def _rolled(asked: Asked) -> dict[str, Any]:
    """What the rolled-back namespace held at the record times before the rollback."""
    store, out = asked.store, {}
    for name, key, at in (
        ("kept first", "kept", asked.kept_first),
        ("kept second", "kept", asked.kept_second),
        ("added", "added", asked.kept_second),
    ):
        answer = stable(await store.get(ROLLED, key, None, at))
        out[name] = {part: answer.get(part) for part in HELD}
    listed = await store.ok("memory.list", **store.scope(ROLLED), known_as_of=asked.kept_second)
    out["list"] = [(e["memory_key"], e["version"]) for e in listed["entries"]]
    return out


async def _after_rollback(asked: Asked, client: Any) -> None:
    """A rollback writes new versions: what the namespace held at a record time before
    it ran is what it held, and the changes across it name what the rollback wrote."""
    store = asked.store
    before = await _rolled(asked)
    assert before["kept first"]["value"] == "the lock opens at dawn", before
    ran = datetime.now(UTC)
    done = await store.ok(
        "namespace.rollback",
        namespace=ROLLED.namespace,
        as_of=asked.kept_first + timedelta(microseconds=1),
        dry_run=False,
    )
    wrote = {step["memory_key"]: step["action"] for step in done["sample"]}
    assert wrote == {"kept": "reinstate", "added": "remove"}, done
    assert await _rolled(asked) == before
    today = await store.ok("memory.get", **store.key(ROLLED, "kept"))
    assert today["value"] == "the lock opens at dawn", today
    gone = await store.ok("memory.get", **store.key(ROLLED, "added"))
    assert gone["found"] is False, gone
    across = await store.ok("memory.changes", namespace=ROLLED.namespace, since=ran)
    assert {c["memory_key"]: c["kind"] for c in across["changes"]} == {
        "kept": "revised",
        "added": "deleted",
    }, across


async def _after_retention_change(asked: Asked, client: Any) -> None:
    """A window shorter than a key's age takes the key out of the answer, and the
    coverage block says which window did."""
    store, place = asked.store, Place(RETAINED, "")
    at = asked.old_at + timedelta(days=15)
    before = stable(await store.get(place, "chart", None, at))
    assert said(before) == OLD and "retention_window" not in gap_reasons(before), before
    register_aged(client, store.org, RETAINED, retention_days=30)
    after = stable(await store.get(place, "chart", None, at))
    assert (after["found"], after["verdict"]) == (False, "not_retained"), after
    assert OLD not in str(after) and "retention_window" in gap_reasons(after), after
    assert covered(after)["retention_days"] == 30, after
    assert covered(after) != covered(before)


def _vectors(asked: Asked, client: Any) -> dict[str, int]:
    """The vector rows of the worked example's namespace, counted by model."""
    rows = client.query(
        "SELECT embedding_model, count() FROM loom.memory_embeddings FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} GROUP BY embedding_model",
        parameters={"org": asked.store.org, "ns": DESK.namespace},
    ).result_rows
    return {str(model): int(count) for model, count in rows}


def _refile(asked: Asked, client: Any, source: str, target: str) -> int:
    """File the namespace's vector rows of the model `source` under `target`, and
    delete them where they were: the model is part of the table's key, so a row
    cannot be renamed in place. Answers how many rows moved."""
    scope = {"org": asked.store.org, "ns": DESK.namespace, "source": source}
    moved = _vectors(asked, client).get(source, 0)
    # The filter is in the inner query: beside `REPLACE` it would test the new name.
    client.command(
        "INSERT INTO loom.memory_embeddings SELECT * REPLACE ({target:String} AS embedding_model)"
        " FROM (SELECT * FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND embedding_model = {source:String})",
        parameters={**scope, "target": target},
    )
    client.command(
        "DELETE FROM loom.memory_embeddings WHERE org = {org:String}"
        " AND namespace = {ns:String} AND embedding_model = {source:String}",
        parameters=scope,
        settings={"lightweight_deletes_sync": 2},
    )
    return moved


async def _searched(asked: Asked) -> dict[str, dict[str, Any]]:
    """The answers to the two search questions, each stating that the order and the
    vectors it ranked by are today's."""
    answers = await asked.answers()
    out = {name: answers[name] for name in SEARCHES}
    for name, answer in out.items():
        assert {"ranking", "vectors"} <= set(covered(answer)["todays"]), (name, answer)
    return out


async def _words_only(asked: Asked, before: dict[str, dict[str, Any]]) -> None:
    """With no vector of the live model, each search returns the keys and the versions
    it returned with them, every hit matched by its words."""
    assert any(answer["results"] for answer in before.values()), before
    for name, answer in (await _searched(asked)).items():
        hits = answer["results"]
        held = [(hit["memory_key"], hit["version"]) for hit in before[name]["results"]]
        assert [(hit["memory_key"], hit["version"]) for hit in hits] == held, (name, hits, held)
        assert {hit["matched_on"] for hit in hits} <= {"words"}, (name, hits)


async def _after_reembed(asked: Asked, client: Any) -> None:
    """The namespace's vectors are filed under another model, as after a change of
    embedder, and `loom reembed` builds them again for the live one. While they are
    off the live model a search answers by words alone; after the command it reads
    the same versions, and the order and the vectors are still stated as today's."""
    before = await _searched(asked)
    (live,) = _vectors(asked, client)
    assert _refile(asked, client, live, ASIDE) > 0
    await _words_only(asked, before)
    scope = ["--org", asked.store.org, "--namespace", DESK.namespace]
    ran = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "server.cli", "reembed", *scope, "--delete-old"],
        cwd=ROOT,
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert ran.returncode == 0, ran.stdout[-400:] + ran.stderr[-400:]
    built = _vectors(asked, client)
    assert set(built) == {live} and built[live] > 0, (built, ran.stdout[-400:])
    await _searched(asked)


async def _after_rebuild(asked: Asked, client: Any) -> None:
    """The namespace's vector rows of the live model are deleted. A search still
    answers, every hit matched by its words, and with the rows back it answers as
    before. No command builds a vector for a row that is deleted, so the rows are put
    back from the copy this case set aside."""
    before = await _searched(asked)
    (live,) = _vectors(asked, client)
    assert _refile(asked, client, live, ASIDE) > 0
    await _words_only(asked, before)
    _refile(asked, client, ASIDE, live)
    assert set(_vectors(asked, client)) == {live}


EVENTS: dict[str, Callable[[Asked, Any], Awaitable[None]]] = {
    "merge": _after_merge,
    "reembed": _after_reembed,
    "rebuild": _after_rebuild,
    "retention_change": _after_retention_change,
    "rollback": _after_rollback,
}


@pytest.mark.parametrize(
    "event",
    [
        pytest.param("merge", marks=pytest.mark.destructive),
        "reembed",
        "rebuild",
        "retention_change",
        "rollback",
    ],
)
async def test_stable_after(asked: Asked, ch_client_module: Any, event: str) -> None:
    """The twenty questions are answered the same before and after the event; the
    answers the event is meant to change are checked by the event, each with its
    coverage block."""
    before = await asked.answers()
    await EVENTS[event](asked, ch_client_module)
    after = await asked.answers()
    moved = [name for name in before if after[name] != before[name]]
    assert moved == [], {name: (before[name], after[name]) for name in moved[:2]}


@pytest.mark.destructive
async def test_same_answer_after_restart_and_merge(asked: Asked, ch_client_module: Any) -> None:
    """Two server processes on one store answer the twenty questions alike; one is
    restarted and the tables are merged, and both answer as before: nothing an answer
    for another time rests on lives in a process."""
    from tests.integration._spawn import loom_server

    def server(name: str) -> contextlib.AbstractContextManager[str]:
        env = {"LOOM_BACKGROUND_WORKERS": "off", "LOOM_INSTANCE_LABEL": f"it:{name}"}
        return loom_server(name, env)

    with contextlib.ExitStack() as running:
        first = running.enter_context(server("past-time-stable-one"))
        with server("past-time-stable-two") as second:
            before = await asked.answers(first)
            assert await asked.answers(second) == before
        _merge(ch_client_module)
        restarted = running.enter_context(server("past-time-stable-two"))
        assert await asked.answers(restarted) == before
        assert await asked.answers(first) == before
