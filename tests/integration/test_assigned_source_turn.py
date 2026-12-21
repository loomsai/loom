"""A worker beside an account host syncs an assigned source, against ClickHouse and a
running server: the worker package's `run_once` reads the upstream through the host's
two functions and reaches Loom through the server's generic op tool at `/mcp`.

The upstream is the hand-built server of the mapped reader's proof
(`source_worker/tests/fixtures/mapped/example`): its tool definitions and the answer of
each call the fixtures hold. A call they do not hold fails that one document. The cases
about access lists bind a scripted reader instead, which fetches one document with the
upstream's list and one without. The test imports the worker package, which is
installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from loom_source_worker.host import LOOM_REF, HostLimits, RunSummary, run_once
from loom_source_worker.host_backend import READER
from loom_source_worker.mapping import digest, load
from loom_source_worker.sync import ACCESS_LISTS
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import (
    Listed,
    Page,
    ReaderError,
    SourceReader,
    SyncAccess,
    SyncDocument,
    ToolDefinition,
    ToolResult,
)

from tests.integration._eventually import within_cache_life
from tests.integration._resources import unique_org
from tests.integration.test_assigned_source_ch import _aged
from tests.integration.test_knowledge_source_expiry import _pass_over
from tests.integration.test_source_worker_turn_ch import HOME, HOST, WORKER, _post, _shown

_FIXTURES = Path(__file__).resolve().parents[2] / "source_worker/tests/fixtures/mapped/example"
_MAPPING = (_FIXTURES / "mapping.json").read_bytes()
NAME = "handbook"
REF = "docs"
QUERY = "roll the canary and watch its error rate"
_NO_COUNTS = dict.fromkeys(
    (
        "listed",
        "uploaded",
        "unchanged",
        "too_large",
        "failed",
        "over_cap",
        "over_cap_moved",
        "over_budget",
        "absent",
        "access_missing",
        "withheld_n1",
    ),
    0,
)
# The fixtures list four documents: one reads whole, one is cut short and two have no
# fetch among the fixtures.
_FIRST = {**_NO_COUNTS, "listed": 4, "uploaded": 1, "too_large": 1, "failed": 2}


class _Host:
    """An account host for one agent. Its gateway holds the agent's Loom token and the
    upstream connection `docs`; the worker is given two functions and no credential."""

    def __init__(self, base: str, org: str, token: str, mappings: Path) -> None:
        self._base, self._org, self._token, self._mappings = base, org, token, mappings
        self.allowed = frozenset({REF})
        # The Loom ops the worker sent, by name.
        self.ops: list[str] = []
        # The calls made on the upstream connection: `list_tools`, and each tool called.
        self.upstream: list[str] = []
        entries = json.loads((_FIXTURES / "tools.json").read_text())
        self._tools = [
            ToolDefinition(
                entry["name"],
                entry["inputSchema"],
                entry.get("outputSchema"),
                entry["annotations"]["readOnlyHint"] is True,
            )
            for entry in entries
        ]
        self._answers = [
            json.loads(path.read_text())
            for path in sorted(_FIXTURES.glob("*.json"))
            if path.name.startswith(("list_", "fetch"))
        ]

    async def list_tools(self, ref: str) -> list[ToolDefinition]:
        if ref != REF:
            raise ReaderError("server_off")
        self.upstream.append("list_tools")
        return list(self._tools)

    async def call_tool(self, ref: str, tool: str, arguments: dict[str, Any]) -> ToolResult:
        if ref == LOOM_REF:
            return await self._loom(tool, arguments)
        if ref != REF:
            raise ReaderError("server_off")
        self.upstream.append(tool)
        for call in self._answers:
            if (call["name"], call["arguments"]) == (tool, arguments):
                result = call["result"]
                texts = [block["text"] for block in result["content"]]
                return ToolResult(result.get("structuredContent"), texts, result["isError"])
        raise ReaderError("protocol")

    async def _loom(self, tool: str, arguments: dict[str, Any]) -> ToolResult:
        """One call of the server's op tool with the agent's token. A refusal the server
        names in a JSON-RPC error is answered as an error result, as the worker's client
        expects; any other failure is the channel's."""
        self.ops.append(arguments["op"])
        call = {
            "jsonrpc": "2.0",
            "id": len(self.ops),
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        try:
            answered = await self._client.post("/mcp", json=call, headers=headers)
        except httpx.HTTPError:
            raise ReaderError("upstream_unavailable") from None
        if answered.status_code != 200:
            raise ReaderError("upstream_unavailable")
        reply = answered.json()
        if "error" in reply:
            data = reply["error"].get("data")
            if isinstance(data, dict) and "code" in data:
                return ToolResult(data, [], True)
            raise ReaderError("upstream_unavailable")
        result = reply["result"]
        texts = [block["text"] for block in result["content"] if block["type"] == "text"]
        return ToolResult(result.get("structuredContent"), texts, result["isError"])

    async def run(self) -> RunSummary:
        """One run of the host's job."""
        async with httpx.AsyncClient(base_url=self._base, timeout=60) as self._client:
            return await run_once(
                call_tool=self.call_tool,
                list_tools=self.list_tools,
                mappings_dir=self._mappings,
                allowed_refs=self.allowed,
                org=self._org,
                home_namespace=HOME,
                limits=HostLimits(request_bytes=1_000_000),
            )

    def puts(self) -> int:
        return self.ops.count("knowledge.source.worker.put")


def _assigned(
    base: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
    label: str,
    *,
    access: str = "namespace",
    host: type[_Host] = _Host,
) -> tuple[str, str, str, _Host]:
    """A fresh org whose agent has its home, and one source an administrator assigned to
    it with `access` on the mapping the host holds: the org, the administrator's token,
    the source's id and the agent's `host`. A mirrored source lists every document each
    turn, so it is assigned without `changed_since`."""
    org = worker_source_org(unique_org(label))
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    mappings = tmp_path / "mappings"
    mappings.mkdir()
    (mappings / "docs.json").write_bytes(_MAPPING)
    administrator = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": NAME,
            "worker_subject": WORKER,
            "reader": READER,
            "ref": REF,
            "generation": 1,
            "profile_digest": digest(load(_MAPPING)),
            "selection": "listed",
            "changed_since": access == "namespace",
            "items": [{"id": "scope-0001"}],
            **({"access": access} if access != "namespace" else {}),
        },
    )
    assert made.status_code == 200, made.text[:300]
    agent = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    return org, administrator, made.json()["source_id"], host(base, org, agent, mappings)


def _copy(source_id: str, document_id: str) -> str:
    """The address of the source's copy of the upstream's `document_id`."""
    return f"source-doc:{source_id}:{hashlib.sha256(document_id.encode()).hexdigest()}"


def _hits(base: str, member: str, org: str) -> dict[str, dict[str, Any]]:
    """What a member's search finds in the agent's namespace, by address."""
    found = _post(base, member, "knowledge.search", {"org": org, "namespace": HOME, "query": QUERY})
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"]: hit for hit in found.json()["results"]}


def _sync_now(base: str, mint_test_token: Any, org: str, *, full: bool = False) -> None:
    """A writer of the namespace asks for a turn, which the next claim then answers;
    with `full`, for one that lists everything."""
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    at = {"org": org, "namespace": HOME, "name": NAME, "full": full}
    asked = _post(base, writer, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]


@pytest.mark.asyncio
async def test_a_host_worker_imports_an_assigned_source_until_its_registrant_removes_it(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the run does not upload the document the upstream serves, when a
    member's hit of it does not name its source, when a second turn uploads it again,
    when a connection the host turned off still reads or loses its copies, or when a
    hit remains after the registrant removed the source."""
    base = control_plane_url
    org, administrator, source_id, host = _assigned(
        base, mint_test_token, ch_client, worker_source_org, tmp_path, "host-turn"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    uri = _copy(source_id, "doc-0001")

    # The first run claims the source, lists the container and uploads what reads.
    first = await host.run()
    (turn,) = first.turns
    assert (turn.outcome, turn.listing, turn.error) == ("done", "complete", "")
    assert turn.counts == _FIRST and host.puts() == 1
    assert first.served and first.attention == []
    sync = _shown(base, member, org)
    assert sync["status"] == "ok" and sync["verified_at"]
    hit = _hits(base, member, org)[uri]
    assert hit["source_class"] == "imported"
    assert (hit["title"], hit["source_link"]) == (
        "Deploy runbook",
        "https://docs.example.test/doc-0001",
    )
    assert hit["synced_from"] == {
        "name": NAME,
        "kind": READER,
        "document_id": "doc-0001",
        "synced_at": sync["verified_at"],
        "uploaded_by": WORKER,
    }

    # Nothing is due: a run sends one claim. A requested turn lists what changed since
    # the checkpoint the first turn committed; a full one lists everything again. Neither
    # uploads: the copy has the listed revision.
    assert (await host.run()).turns == []
    _sync_now(base, mint_test_token, org)
    (since,) = (await host.run()).turns
    assert since.counts == {**_NO_COUNTS, "listed": 1, "failed": 1}
    _sync_now(base, mint_test_token, org, full=True)
    (again,) = (await host.run()).turns
    assert again.counts == {**_FIRST, "uploaded": 0, "unchanged": 1} and host.puts() == 1

    # The host turns the connection off: the next turn reads nothing, the source waits
    # for a person and its copy is still served.
    host.allowed = frozenset()
    _sync_now(base, mint_test_token, org)
    off = await host.run()
    assert [(t.error, t.counts, t.retired) for t in off.turns] == [
        ("tool_not_allowed", _NO_COUNTS, 0)
    ]
    waiting = {"namespace": HOME, "name": NAME, "status": "blocked", "reason": "tool_not_allowed"}
    assert off.attention == [waiting]
    sync = _shown(base, member, org)
    assert (sync["status"], sync["reason"]) == ("blocked", "tool_not_allowed")
    assert uri in _hits(base, member, org)

    # The registrant removes the source: no hit and no read of the copy remains.
    remove = {"org": org, "namespace": HOME, "name": NAME, "confirm": NAME}
    removed = _post(base, administrator, "knowledge.source.remove", remove)
    assert removed.status_code == 200, removed.text[:300]
    assert removed.json() == {
        "name": NAME,
        "documents_pending": 0,
        "documents_on_hold": 0,
        "copies": "retiring",
        "documents_withheld": False,
        "change_id": "",
    }
    assert uri not in _hits(base, member, org)
    got = _post(base, member, "knowledge.get", {"org": org, "namespace": HOME, "source_uri": uri})
    assert got.status_code == 200 and got.json()["found"] is False, got.text[:300]
    assert (await host.run()) == RunSummary()


@pytest.mark.asyncio
async def test_a_quiet_assigned_turn_sends_the_stated_requests(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when a requested turn of an assigned source that uploads nothing makes more
    or fewer calls on the upstream connection, or sends more or fewer Loom operations,
    than tests/unit/source_quiet_turns.py and the page state, or when one run of the
    worker starts another number of turns than they say."""
    from tests.unit.source_quiet_turns import (
        ASSIGNED_LOOM_OPS,
        ASSIGNED_TURNS_A_RUN,
        ASSIGNED_UPSTREAM_CALLS,
    )

    base = control_plane_url
    org, _, _, host = _assigned(
        base, mint_test_token, ch_client, worker_source_org, tmp_path, "host-quiet"
    )
    (first,) = (await host.run()).turns
    assert (first.outcome, first.counts) == ("done", _FIRST) and host.puts() == 1

    _sync_now(base, mint_test_token, org)
    host.upstream.clear()
    sent = len(host.ops)
    (quiet,) = (await host.run()).turns
    assert (quiet.outcome, quiet.error, quiet.retired) == ("done", "", 0)
    assert quiet.counts["uploaded"] == 0 and host.puts() == 1
    assert len(host.upstream) == ASSIGNED_UPSTREAM_CALLS, host.upstream
    assert len(host.ops) - sent == ASSIGNED_LOOM_OPS, host.ops[sent:]
    assert HostLimits().turns == ASSIGNED_TURNS_A_RUN


@pytest.mark.asyncio
async def test_a_parked_host_workers_copies_are_retired_past_the_age_bound_and_imported_again(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the copy of a source whose worker ran no turn within the bound is
    still found, when a turn starts while its retirement entry waits, or when the
    worker's next run does not import the document again."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.store import source_retirements as queue
    from server.settings import settings

    base = control_plane_url
    org, _, source_id, host = _assigned(
        base, mint_test_token, ch_client, worker_source_org, tmp_path, "host-parked"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    uri = _copy(source_id, "doc-0001")
    assert [turn.counts for turn in (await host.run()).turns] == [_FIRST]
    assert uri in _hits(base, member, org)

    def parked(ago: timedelta) -> None:
        """The source's state as a worker leaves it whose last turn ended `ago`."""
        key = f"knowledge_source:{NAME}"
        (row,) = ch_client.query(
            "SELECT state_value, detail FROM loom.code_index_state FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
            parameters={"org": org, "ns": HOME, "key": key},
        ).result_rows
        ended = (datetime.now(UTC) - ago).replace(microsecond=0).isoformat()
        detail = {**json.loads(row[1]), "verified_at": ended, "turn_ended_at": ended}
        ch_client.insert(
            "loom.code_index_state",
            [[org, HOME, key, row[0], json.dumps(detail)]],
            column_names=["org", "namespace", "state_key", "state_value", "detail"],
        )

    entry = queue.Retirement(org, HOME, NAME, source_id, "mcp", HOME, queue.EXPIRED)
    bound = timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds))
    ch = get_client()
    try:
        await ch.connect()
        # The agent's machine was parked past the bound: a pass retires the copy.
        parked(bound + timedelta(hours=1))
        with _pass_over(entry):
            await cleanup.run_once()
        assert await queue.pending(entry)
        assert uri not in _hits(base, member, org)
        assert _shown(base, member, org)["copies_expired_at"]

        # The machine wakes while the entry waits for an upload still in flight: no turn.
        assert (await host.run()).turns == []
        assert host.puts() == 1

        # Past the entry's age it is cleared, and the next run imports the source again.
        await queue.write(_aged(entry), pending=True)
        with _pass_over(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        assert [turn.counts for turn in (await host.run()).turns] == [_FIRST]
        assert host.puts() == 2
        # Each process of the server but the one that took the commit keeps the stamp
        # it read while the source was past the bound.
        assert await within_cache_life(lambda: uri in _hits(base, member, org))
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


# Who the scripted reader's list admits.
LISTED_READER = "ana@example.com"


class _Permissioned:
    """A reader that lists two documents and fetches `restricted` with the upstream's
    access list, read at the fetch, and `open` without one. `lists` holds each list it
    fetched, by document."""

    budgeted = True

    def __init__(self) -> None:
        self.lists: dict[str, SyncAccess] = {}

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        items = [Listed(key, "r1", "", key.title(), "") for key in ("open", "restricted")]
        yield Page(items, [], "end", True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        access = None
        if document_id == "restricted":
            access = SyncAccess(emails=(LISTED_READER,), checked_at=datetime.now(UTC).isoformat())
            self.lists[document_id] = access
        return SyncDocument(
            id=document_id,
            title=f"{document_id.title()} runbook",
            text=f"# {document_id.title()} runbook\n\nBefore a release, {QUERY}.",
            link="",
            revision="r1",
            modified_at="",
            access=access,
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"


class _PermissionedBackend:
    """The backend `run_once` builds, binding each source of the host's home namespace
    to `reader`."""

    def __init__(self, reader: _Permissioned, *_: Any, home_namespace: str, **__: Any) -> None:
        self._reader, self._home = reader, home_namespace

    async def bind(self, binding: SyncBinding) -> SourceReader:
        assert binding.namespace == self._home
        return self._reader

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True


def _permissioned(monkeypatch: pytest.MonkeyPatch) -> _Permissioned:
    """The reader every host backend `run_once` builds binds each source to."""
    reader = _Permissioned()
    monkeypatch.setattr(
        "loom_source_worker.host.HostBackend", partial(_PermissionedBackend, reader)
    )
    return reader


class _ListlessServer(_Host):
    """The host of a server that stores no access list: each claim answer's
    `server_features` lacks `access_lists`."""

    async def _loom(self, tool: str, arguments: dict[str, Any]) -> ToolResult:
        result = await super()._loom(tool, arguments)
        answer = result.structured
        if arguments["op"] == "knowledge.source.worker.claim" and isinstance(answer, dict):
            features = [one for one in answer.get("server_features", []) if one != ACCESS_LISTS]
            result = ToolResult({**answer, "server_features": features}, [], result.is_error)
        return result


def _live_copies(ch_client: Any, org: str) -> list[tuple[str, str, str]]:
    """Every live document of `org`, in any namespace: its namespace, address and stored
    access list."""
    rows = ch_client.query(
        "SELECT namespace, source_uri, access_json FROM loom.documents FINAL "
        "WHERE org = {org:String} AND superseded_at IS NULL ORDER BY namespace, source_uri",
        parameters={"org": org},
    ).result_rows
    return [(row[0], row[1], row[2]) for row in rows]


def _committed_counts(ch_client: Any, org: str) -> dict[str, int]:
    """The counts the source's last commit carried, as its state row holds them."""
    (row,) = ch_client.query(
        "SELECT detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": HOME, "key": f"knowledge_source:{NAME}"},
    ).result_rows
    return dict(json.loads(row[0])["counts"])


@pytest.mark.asyncio
async def test_a_server_without_lists_gets_no_permissioned_copy(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a host worker whose claims name no `access_lists` uploads a document
    that carries an access list, when a copy of it lands in the namespace or in any
    mirror, when the document without a list is not uploaded, or when the turn's last
    commit does not count the one it withheld."""
    _permissioned(monkeypatch)
    org, _, source_id, host = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        tmp_path,
        "host-withheld",
        host=_ListlessServer,
    )

    (turn,) = (await host.run()).turns

    assert (turn.outcome, turn.listing, turn.error) == ("done", "complete", "")
    counts = {**_NO_COUNTS, "listed": 2, "uploaded": 1, "withheld_n1": 1}
    assert turn.counts == counts and host.puts() == 1
    assert [copy[:2] for copy in _live_copies(ch_client, org)] == [(HOME, _copy(source_id, "open"))]
    # The server holds every count it declares; a reader without a field profile did
    # none of its work.
    profiled = ("fields_dropped", "redactions_domain", "redactions_mask", "redactions_drop")
    zero = dict.fromkeys((*profiled, "profile_refused"), 0)
    assert _committed_counts(ch_client, org) == {**counts, **zero}


@pytest.mark.asyncio
async def test_a_mirrored_host_turn_stores_the_list_in_the_mirror(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a host worker's turn of a mirrored source does not send a document's
    access list, when the copy lands anywhere but the namespace's mirror or holds
    another list or another time it was read, or when the document without a list is
    stored or counted other than `access_missing`."""
    reader = _permissioned(monkeypatch)
    org, _, source_id, host = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        tmp_path,
        "host-mirrored",
        access="mirrored",
    )

    (turn,) = (await host.run()).turns

    assert (turn.outcome, turn.listing, turn.error) == ("done", "complete", "")
    counts = {**_NO_COUNTS, "listed": 2, "uploaded": 1, "access_missing": 1}
    assert turn.counts == counts and host.puts() == 2
    ((namespace, uri, access_json),) = _live_copies(ch_client, org)
    assert namespace.startswith("acl-")
    assert uri == f"{_copy(source_id, 'restricted')}#{source_id}"
    stored = json.loads(access_json)
    checked_at = datetime.fromisoformat(stored.pop("checked_at"))
    assert checked_at == datetime.fromisoformat(reader.lists["restricted"].checked_at)
    assert stored == {
        "anyone": False,
        "domains": [],
        "emails": [LISTED_READER],
        "groups": [],
        "owner": "",
        "unread": False,
    }
