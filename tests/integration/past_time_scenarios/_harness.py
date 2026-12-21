"""The store the past-time scenarios are written to and read from: the surfaces a
caller uses, the arrival rule a client follows, and the checks every path shares.

World dates are offsets in days from the run's start `T0`; no test compares a literal
date with the clock. A record time is the microsecond of the version stamp a write
answers with. Every scenario is written before any is read, and the reads start one
settle window later, so each answer is a settled one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from server.core.past_time import bound_time
from tests.integration._eventually import eventually
from tests.integration._resources import past_admission_contention, past_rate_limit

AGENT = "scenario"
PATHS = ("exact", "search", "ask", "record", "graph")
SURFACES = ("api", "sdk", "cli", "mcp")
ROOT = Path(__file__).resolve().parents[3]
# What a read by key, by id, in bulk and in a list must agree on.
CORE = ("verdict", "value", "version")
# The fields of an answer that differ between two requests for the same thing.
VOLATILE = frozenset({"request_id", "took_ms", "latency_ms", "elapsed_ms", "stage_ms", "timings"})

Instant = datetime | float | None
World = dict[str, Any]


@dataclass(frozen=True)
class Source:
    """One piece of evidence: a value and the span it says held, in days from `T0`."""

    value: str
    valid_from: float
    valid_to: float | None = None


@dataclass(frozen=True)
class Place:
    """Where one scenario lives under one arrival order."""

    namespace: str
    user_id: str


@dataclass(frozen=True)
class Scenario:
    """One scenario: what is written, and the checks that must hold on each path.

    `write` runs once for each arrival order and returns the facts its checks read
    (record times, ids). A check returns its answers to the scenario's world-time
    questions, which must be equal in every arrival order."""

    id: str
    write: Callable[[Store, Place, Sequence[int]], Awaitable[dict[str, Any]]]
    checks: Mapping[str, Callable[[Store, Place, dict[str, Any]], Awaitable[World]]]
    orders: tuple[tuple[int, ...], ...] = ((),)
    # The `loom history` commands it runs.
    commands: frozenset[str] = field(default_factory=frozenset)
    # It erases a user: until the erasure answers, every namespace of the organization
    # refuses intake (`scopes.may_cover`), so it is written after the other scenarios.
    erases_a_user: bool = False


def stamp_time(version: int | str) -> datetime:
    """The record time of the version stamped `version`."""
    return bound_time(int(version))


def before(version: int | str) -> datetime:
    """The last record time that does not hold `version`."""
    return stamp_time(version) - timedelta(microseconds=1)


def wire(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: v.isoformat() if isinstance(v, datetime) else v
        for k, v in fields.items()
        if v is not None
    }


def stable(answer: Any) -> Any:
    """`answer` without the fields that differ between two requests for the same thing."""
    if isinstance(answer, dict):
        return {k: stable(v) for k, v in answer.items() if k not in VOLATILE}
    if isinstance(answer, list):
        return [stable(v) for v in answer]
    return answer


def said(answer: Mapping[str, Any]) -> Any:
    """What an answer says a key held: its text, or its verdict when it serves none."""
    return answer["value"] if answer["verdict"] == "value" else answer["verdict"]


def covered(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The answer's coverage block: every answer for another time carries one."""
    block = answer.get("coverage")
    assert isinstance(block, dict) and block.get("summary"), f"no coverage block: {answer}"
    return block


def gap_reasons(answer: Mapping[str, Any]) -> set[str]:
    return {gap["reason"] for gap in covered(answer)["gaps"]}


def level(answer: Mapping[str, Any], kind: str) -> str | None:
    return next((k["level"] for k in covered(answer)["kinds"] if k["kind"] == kind), None)


def insert_version(
    client: Any, scope: Mapping[str, str], key: str, text: str, at: datetime, **fields: Any
) -> int:
    """Insert one version of `key` stamped `at` straight into the store and return its
    stamp: no public op writes a version older than now. `scope` names the org, the
    namespace and the agent; the history view writes the version row."""
    at = at.replace(microsecond=0)
    row = {
        "user_id": "-",
        "session_id": "-",
        **scope,
        "memory_key": key,
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join([*scope.values(), key]))),
        "memory_type": "semantic",
        "value": text,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "version": int(at.timestamp()) * 1_000_000_000,
        "created_at": at,
        "updated_at": at,
        "actor": "human:first-writer",
        "source_class": "asserted",
        **fields,
    }
    client.insert("loom.memory", [list(row.values())], column_names=list(row))
    return int(row["version"])


def register_aged(client: Any, org: str, namespace: str, *, retention_days: int) -> None:
    """The namespace's directory row, registered long before its retention window."""
    client.command(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
        " created_at, updated_at) SELECT {org:String}, {ns:String}, 'owner@loom.test',"
        " {days:UInt16}, now() - INTERVAL 400 DAY, now()",
        parameters={"org": org, "ns": namespace, "days": retention_days},
    )


class Store:
    """One organization on the server under test, and the calls the scenarios make."""

    def __init__(self, base_url: str, org: str) -> None:
        self.base_url = base_url
        self.org = org
        self.t0 = datetime.now(UTC).replace(microsecond=0)
        self.token = self.token_for("scenario-writer")
        self.settle_s = 0.0

    def token_for(self, subject: str, **claims: Any) -> str:
        """An hour-long token: the reads start one settle window after the writes. A
        module fixture builds the store, so the function-scoped `mint_test_token` is out
        of reach."""
        claims.setdefault("namespaces", ["*"])
        claims.setdefault("roles", ["org_admin", "admin", "writer"])
        from server.auth.jwt import mint_token

        claims.setdefault("is_service_account", True)
        return mint_token(org=self.org, subject=subject, ttl_seconds=3600, **claims)

    def at(self, days: float) -> datetime:
        """The world date `days` from `T0`."""
        return self.t0 + timedelta(days=days)

    def instants(self, as_of: Instant = None, known_as_of: Instant = None) -> dict[str, Any]:
        """The time fields of a read; a number is a world date in days from `T0`."""
        world = self.at(as_of) if isinstance(as_of, (int, float)) else as_of
        return wire({"as_of": world, "known_as_of": known_as_of})

    # ------------------------------------------------------------------ the api surface

    async def post(
        self, op: str, body: Mapping[str, Any], *, token: str = "", headers: Mapping[str, str] = {}
    ) -> httpx.Response:
        sent = {"org": self.org, **wire(body)}
        auth = {"Authorization": f"Bearer {token or self.token}", **headers}
        async with httpx.AsyncClient(base_url=self.base_url, timeout=120) as client:
            return await past_rate_limit(lambda: client.post(f"/v1/{op}", json=sent, headers=auth))

    async def ok(self, op: str, *, token: str = "", **body: Any) -> dict[str, Any]:
        r = await self.post(op, body, token=token)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def refused(self, op: str, status: int, code: str, **body: Any) -> dict[str, Any]:
        r = await self.post(op, body)
        detail = r.json().get("detail") if r.status_code != 200 else r.json()
        assert r.status_code == status and detail["code"] == code, f"{op}: {r.status_code} {r.text}"
        return dict(detail)

    async def authority(self) -> str:
        """The store that holds live memory on the server under test: `clickhouse` or
        `postgres`."""
        async with httpx.AsyncClient(base_url=self.base_url, timeout=30) as client:
            return str((await client.get("/v1/health")).json()["storage_authority"])

    def scope(self, place: Place) -> dict[str, Any]:
        """The scope of a list, a search or a question: the place's user, where an
        empty one is the absent user."""
        return {"namespace": place.namespace, "agent": AGENT, "user_id": place.user_id}

    def key(self, place: Place, key: str) -> dict[str, Any]:
        return {**self.scope(place), "memory_key": key}

    # ------------------------------------------------------------------ writes

    async def written(self, op: str, *, token: str = "", **body: Any) -> dict[str, Any]:
        """The 200 answer of a `memory.set` or a `memory.amend`. The scenarios are written
        several at once in one organization, and under the Postgres authority one's
        write can be refused as contended by another's (503 `ADMISSION_CONTENDED`). It is
        then sent again (`past_admission_contention`): a set is idempotent, and a refused
        amend stored nothing, being one insert of both its rows. `post`, `ok` and
        `refused` do not send a contended call again."""
        r = await past_admission_contention(lambda: self.post(op, body, token=token))
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def set(self, place: Place, key: str, value: str, **fields: Any) -> dict[str, Any]:
        """One `memory.set`; the answer carries the record time of its version."""
        body = {**self.key(place, key), "memory_type": "semantic", "value": value, **fields}
        out = await self.written("memory.set", **body)
        assert not out["noop"], f"{key}: the write changed nothing: {out}"
        return {**out, "recorded_at": stamp_time(out["version"])}

    async def published(self, place: Place) -> None:
        """Under the Postgres authority a write answers at its commit and its rows reach
        ClickHouse at the next publication: wait until the place's namespace owes
        ClickHouse no memory row. Under the ClickHouse authority the write stored them."""
        if await self.authority() != "postgres":
            return
        import asyncpg

        from server.memory.store.pg_memory import MEMORY_ROW

        conn = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
        try:

            async def none_owed() -> bool:
                return await conn.fetchval(
                    "SELECT NOT EXISTS (SELECT 1 FROM loom.memory_deliveries WHERE org = $1"
                    " AND namespace = $2 AND targets & $3 <> 0)",
                    self.org,
                    place.namespace,
                    MEMORY_ROW,
                )

            await eventually(none_owed, description=f"{place.namespace}'s rows in ClickHouse")
        finally:
            await conn.close()

    async def amend(
        self, place: Place, key: str, value: str, start: float, end: float, **fields: Any
    ) -> dict[str, Any]:
        """One `memory.amend` of the span `[start, end)`, in days from `T0`; the record
        time is that of the head the correction wrote again."""
        span = {"valid_from": self.at(start), "valid_to": self.at(end)}
        body = {"namespace": place.namespace, "user_id": place.user_id, "memory_key": key}
        out = await self.written("memory.amend", **body, value=value, **span, **fields)
        assert out["amended"], out
        return {**out, "recorded_at": stamp_time(out["head_version"])}

    async def arrive(
        self, place: Place, key: str, sources: Sequence[Source], order: Sequence[int]
    ) -> list[datetime]:
        """Write `sources` in `order` by the rule a client follows, and answer the record
        time of each arrival. A source whose span starts at or after the key's current
        start is a `memory.set` with its dates; a source about a span before it is a
        `memory.amend` of that span, ending at the current start unless it states an end.
        Nothing in the server turns a late `memory.set` into a correction."""
        current: float | None = None
        recorded = []
        for index in order:
            source = sources[index]
            if current is None or source.valid_from >= current:
                dates = {"valid_at": self.at(source.valid_from)}
                if source.valid_to is not None:
                    dates["valid_to"] = self.at(source.valid_to)
                out = await self.set(place, key, source.value, **dates)
                current = source.valid_from
            else:
                end = current if source.valid_to is None else source.valid_to
                out = await self.amend(place, key, source.value, source.valid_from, end)
            recorded.append(out["recorded_at"])
        return recorded

    # ------------------------------------------------------------------ the exact path

    async def get(
        self,
        place: Place,
        key: str,
        as_of: Instant = None,
        known_as_of: Instant = None,
        **more: Any,
    ) -> dict[str, Any]:
        body = {**self.key(place, key), **self.instants(as_of, known_as_of), **more}
        out = await self.ok("memory.get", **body)
        covered(out)
        return out

    async def exact(
        self,
        place: Place,
        key: str,
        as_of: Instant = None,
        known_as_of: Instant = None,
        *,
        memory_id: str = "",
    ) -> dict[str, Any]:
        """The answer of `memory.get`, once `memory.get_by_id` and `memory.bulk_get` gave
        the same verdict, text and version for the same instants and `memory.list` agreed:
        it lists the key once with that verdict, text, version and status when the read
        by key finds a version, and leaves the key out when it finds none."""
        when = self.instants(as_of, known_as_of)
        scope = self.scope(place)
        got = await self.get(place, key, as_of, known_as_of)
        core = {name: got.get(name) for name in CORE}
        bulk = await self.ok("memory.bulk_get", **scope, memory_keys=[key], **when)
        covered(bulk)
        assert {name: bulk["results"][key].get(name) for name in CORE} == core, (bulk, got)
        if memory_id:
            by_id = await self.ok("memory.get_by_id", memory_id=memory_id, **when)
            covered(by_id)
            assert {name: by_id.get(name) for name in CORE} == core, (by_id, got)
        listed = await self.ok("memory.list", **scope, prefix=key, **when)
        covered(listed)
        served = [
            {name: e.get(name) for name in (*CORE, "status")}
            for e in listed["entries"]
            if e["memory_key"] == key
        ]
        held = [{**core, "status": got.get("status")}] if got["found"] else []
        assert served == held, (listed, got)
        return got

    # ------------------------------------------------------------------ search and ask

    async def search(
        self,
        place: Place,
        query: str,
        as_of: Instant = None,
        known_as_of: Instant = None,
        *,
        op: str = "memory.search",
        **more: Any,
    ) -> dict[str, Any]:
        """One search; the answer's memory hits are under `hits`."""
        body = self.scope(place)
        if op == "search.query":
            del body["agent"]
        out = await self.ok(op, **body, query=query, **self.instants(as_of, known_as_of), **more)
        covered(out)
        hits = out["memory"].get("results", []) if op == "search.query" else out["results"]
        return {**out, "hits": hits}

    @staticmethod
    def hits_of(
        place: Place, key: str, hits: Sequence[Mapping[str, Any]]
    ) -> list[Mapping[str, Any]]:
        """The hits for `key` of the place's user: `search.query` reads every user's
        keys, and two users may hold one key name."""
        users = {place.user_id} if place.user_id else {hit["user_id"] for hit in hits}
        return [hit for hit in hits if hit["memory_key"] == key and hit["user_id"] in users]

    async def sound(
        self,
        place: Place,
        key: str,
        queries: Sequence[str],
        pairs: Sequence[tuple[Instant, Instant]],
        *,
        ops: Sequence[str] = ("memory.search", "search.query"),
    ) -> None:
        """For each pair of instants and each query, a hit for `key` carries the text
        and the version the read by key returns for the same instants, and the key is
        absent when that read serves no text."""
        for as_of, known_as_of in pairs:
            held = await self.get(place, key, as_of, known_as_of)
            for op in ops:
                for query in queries:
                    out = await self.search(place, query, as_of, known_as_of, op=op)
                    for hit in self.hits_of(place, key, out["hits"]):
                        where = f"{op} {query!r} at {as_of}, {known_as_of}: {hit}"
                        assert held["verdict"] == "value", f"{where}; by key: {held['verdict']}"
                        assert str(held["value"]) in hit["content_excerpt"], where
                        assert int(hit["version"]) == int(held["version"]), where

    async def found(
        self,
        place: Place,
        key: str,
        record_times: Sequence[datetime],
        *,
        ops: Sequence[str] = ("memory.search", "search.query"),
    ) -> list[dict[str, Any]]:
        """At each record time alone, a query made of the words the key held then
        returns the key with that text. Answers the hits of the first op."""
        hits = []
        for known_as_of in record_times:
            held = await self.get(place, key, None, known_as_of)
            assert held["verdict"] == "value", (key, known_as_of, held)
            for op in ops:
                out = await self.search(place, str(held["value"]), None, known_as_of, op=op)
                mine = self.hits_of(place, key, out["hits"])
                assert len(mine) == 1, f"{op} at {known_as_of} did not find {key}: {out['hits']}"
                assert str(held["value"]) in mine[0]["content_excerpt"], mine
                assert int(mine[0]["version"]) == int(held["version"]), (mine, held)
                if op == ops[0]:
                    hits.append(mine[0])
        return hits

    async def ask(
        self, place: Place, query: str, as_of: Instant = None, known_as_of: Instant = None
    ) -> dict[str, Any]:
        """One `memory.ask` on the fake model: the context the model was given is
        `results` and `memory_keys`."""
        when = self.instants(as_of, known_as_of)
        out = await self.ok("memory.ask", **self.scope(place), query=query, **when)
        covered(out)
        assert out["abstain"] == (out["source"] == "abstained"), out
        assert out["source"] != "precedent", "an answer for another time reads no precedent"
        return out

    async def asked(
        self,
        place: Place,
        key: str,
        queries: Sequence[str],
        pairs: Sequence[tuple[Instant, Instant]],
    ) -> None:
        """The `sound` rule on the context `memory.ask` gave the model, and the `found`
        rule for each pair that names a record time alone."""
        for as_of, known_as_of in pairs:
            held = await self.get(place, key, as_of, known_as_of)
            for query in queries:
                out = await self.ask(place, query, as_of, known_as_of)
                mine = self.hits_of(place, key, out["results"])
                assert (key in out["memory_keys"]) == bool(mine), out
                for item in mine:
                    where = f"memory.ask {query!r} at {as_of}, {known_as_of}: {item}"
                    assert held["verdict"] == "value", f"{where}; by key: {held['verdict']}"
                    assert str(held["value"]) in item["content_excerpt"], where
                    assert int(item["version"]) == int(held["version"]), where
            if as_of is None and held["verdict"] == "value" and held.get("since") != "deleted":
                out = await self.ask(place, str(held["value"]), None, known_as_of)
                assert key in out["memory_keys"] and out["source"] == "synthesized", out

    # ------------------------------------------------------------------ the other surfaces

    async def sdk_get(self, place: Place, key: str, as_of: Instant, known_as_of: Instant) -> Any:
        from loom import Agent

        world = self.at(as_of) if isinstance(as_of, (int, float)) else as_of
        async with Agent(
            org=self.org,
            namespace=place.namespace,
            agent=AGENT,
            base_url=self.base_url,
            api_key=self.token,
        ) as agent:
            return await agent.memory.get(
                key, user_id=place.user_id, as_of=world, known_as_of=known_as_of
            )

    async def _history(self, command: str, *argv: str) -> subprocess.CompletedProcess[str]:
        """One `loom history <command>` as a subprocess with an empty home."""

        def run() -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory() as home:
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": home,
                    "PYTHONPATH": str(ROOT / "sdk" / "python"),
                    "LOOM_BASE_URL": self.base_url,
                    "LOOM_API_KEY": self.token,
                }
                return subprocess.run(
                    [sys.executable, "-m", "loom", "history", command, *argv],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )

        return await asyncio.to_thread(run)

    async def cli(self, command: str, *argv: str, namespace: str, as_json: bool = True) -> Any:
        """One `loom history <command>` that exits 0: the parsed answer, or with
        `as_json=False` the printed text."""
        tail = ["--namespace", namespace, "--org", self.org, *(["--json"] if as_json else [])]
        done = await self._history(command, *argv, *tail)
        assert done.returncode == 0, f"loom history {command}: {done.stdout[-400:]} {done.stderr}"
        return json.loads(done.stdout) if as_json else done.stdout

    async def cli_refused(self, command: str, *argv: str, namespace: str) -> str:
        """One `loom history <command>` that exits 1 with nothing on standard output:
        what it printed on standard error."""
        done = await self._history(command, *argv, "--namespace", namespace, "--org", self.org)
        assert (done.returncode, done.stdout) == (1, ""), (
            f"loom history {command}: {done.returncode} {done.stdout[-400:]} {done.stderr}"
        )
        return done.stderr

    async def mcp(self, tool: str, arguments: Mapping[str, Any], *, token: str = "") -> Any:
        """One tool call in an MCP session of its own: the result, with the text the
        model reads under `content` and the answer under `structuredContent`."""
        headers = {
            "Authorization": f"Bearer {token or self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": wire(arguments)},
        }
        async with httpx.AsyncClient(base_url=self.base_url, timeout=120) as client:
            r = await past_rate_limit(lambda: client.post("/mcp", json=call, headers=headers))
            await client.delete("/mcp", headers=headers)
        assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
        result = r.json()["result"]
        assert not result.get("isError"), result
        return result

    async def read(
        self,
        surface: str,
        place: Place,
        key: str,
        as_of: Instant = None,
        known_as_of: Instant = None,
    ) -> dict[str, Any]:
        """The read of one key through `surface`. The command line prints the coverage
        sentence as its first line, and the text an MCP client reads starts with it."""
        if surface == "api":
            return await self.get(place, key, as_of, known_as_of)
        if surface == "sdk":
            out = await self.sdk_get(place, key, as_of, known_as_of)
            covered(out)
            return dict(out)
        when = self.instants(as_of, known_as_of)
        if surface == "cli":
            flags = [f for name, at in when.items() for f in (f"--{name.replace('_', '-')}", at)]
            argv = [key, "--agent", AGENT, "--user-id", place.user_id, *flags]
            out = await self.cli("get", *argv, namespace=place.namespace)
            text = await self.cli("get", *argv, namespace=place.namespace, as_json=False)
            assert text.splitlines()[0] == covered(out)["summary"], text
            return dict(out)
        assert surface == "mcp", surface
        arguments = {**self.key(place, key), **when}
        result = await self.mcp("loom_memory_get", arguments)
        out = result["structuredContent"]
        assert result["content"][0]["text"].startswith(covered(out)["summary"]), result
        generic = await self.mcp("loom_op", {"op": "memory.get", "arguments": arguments})
        assert said(generic["structuredContent"]) == said(out), generic
        return dict(out)

    # ------------------------------------------------------------------ typed records

    async def record_schema(self, place: Place, name: str, *fields: str) -> None:
        """Register a schema whose first field is the identity of a record."""
        spec = [{"name": f, "type": "string", "identity": i == 0} for i, f in enumerate(fields)]
        await self.ok("memory_schema.register", namespace=place.namespace, name=name, fields=spec)

    async def record(
        self, place: Place, schema: str, values: Mapping[str, str], **dates: Any
    ) -> dict[str, Any]:
        fields = {name: {"value": value} for name, value in values.items()}
        body = {"namespace": place.namespace, "schema_name": schema, "fields": fields}
        return await self.ok("memory.record.write", **body, **dates)

    async def records(
        self, place: Place, schema: str, as_of: Instant = None, known_as_of: Instant = None
    ) -> list[dict[str, Any]]:
        body = {"namespace": place.namespace, "schema_name": schema}
        out = await self.ok("memory.record.query", **body, **self.instants(as_of, known_as_of))
        covered(out)
        return list(out["rows"])

    # ------------------------------------------------------------------ the settle wait

    async def settle(self, place: Place) -> None:
        """Wait once for the settle window a coverage block names, plus a second: no
        write can land at or below a record time older than that."""
        probe = await self.get(place, "settle-probe", None, datetime.now(UTC))
        self.settle_s = float(covered(probe)["precision"]["settle_s"])
        await asyncio.sleep(self.settle_s + 1)
