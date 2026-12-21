"""`audit.list`'s document check: `document` (an address, or a Drive or Slack link to
it) and `document_source` with `document_day` (a recording source's transcripts by
meeting day). One admin check per call, never per row; the rows are matched on the
address hashes and clear addresses the writers store, and a day's documents on the
`.removed` and `.deferred` rows' source and item time. CH-free: the statements are
recorded (`tests/unit/ch_fake.py`)."""

from __future__ import annotations

from datetime import date
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as handler
from server.insights.store import audit as audit_store
from server.knowledge.app import sources
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.store import sources as sources_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "legal"
TEAM, CHANNEL = "T0123ABCD", "C0123ABCD"
PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p1701234567123456"
DOC = "https://docs.google.com/document/d/1AbC/edit"
# The scope gate itself, before the `admin` fixture stubs it.
_ROW_IN_SCOPE = authz.row_in_scope
_ADMIN = AuthInfo(
    subject="ann", org=ORG, namespaces=(NS,), roles=(handler.Role.ADMIN,), is_service_account=False
)


@pytest.fixture()
def admin(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """The caller is an admin of every namespace; the admin checks asked, recorded."""
    import server.auth.authz as authz
    import server.identity.app.restricted_access as restricted

    asked: list[tuple[str, str, Any]] = []

    async def reach(org: str, namespace: str, role: Any = None) -> bool:
        asked.append((org, namespace, role))
        return True

    async def in_scope(*_: Any, **__: Any) -> bool:
        return True

    async def noted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(authz, "row_in_scope", in_scope)
    monkeypatch.setattr(restricted, "note_restricted_access", noted)
    return asked


@pytest.fixture()
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    fake = RecordingCH().on("FROM loom.audit_log", [])
    return fake.install(monkeypatch, "server.insights.app.audit")


def _check(**fields: Any) -> AuditListInput:
    return AuditListInput(org=ORG, **fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"document": DOC},
        {"namespace": NS, "document_source": "board-calls"},
        {"namespace": NS, "document_day": date(2026, 11, 4)},
        {"namespace": NS, "document": DOC, "document_source": "board-calls"},
        {"namespace": NS, "document": DOC, "document_day": date(2026, 11, 4)},
        {"namespace": NS, "document": "  \n"},
        {"namespace": NS, "document_source": " ", "document_day": date(2026, 11, 4)},
    ],
)
async def test_a_check_without_its_fields_is_refused_before_any_read(
    fields: dict[str, Any], admin: list, ch: RecordingCH
) -> None:
    with pytest.raises(ValidationError) as e:
        await handler.handle_audit_list(_check(**fields))
    assert e.value.code == "VALIDATION_FAILED"
    assert not ch.calls and not admin


@pytest.mark.parametrize("field", ["document", "document_source"])
def test_an_empty_value_is_refused_by_the_input(field: str) -> None:
    """Fails when `document: ""` reaches the handler: read as no filter, it answered every
    row of the namespace, with no admin check, as the document's record."""
    with pytest.raises(pydantic.ValidationError):
        AuditListInput(org=ORG, namespace=NS, **{field: ""})


@pytest.mark.parametrize(
    "fields",
    [
        {"document": DOC},
        {"document_source": "board-calls", "document_day": date(2026, 11, 4)},
    ],
)
async def test_a_writer_cannot_check_a_document(
    fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch, ch: RecordingCH
) -> None:
    """Fails when a check is answered for a caller below namespace admin: it would list
    what was deleted and why to a writer."""
    import server.auth.authz as authz

    async def writer(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", writer)
    with pytest.raises(AuthInsufficientError) as e:
        await handler.handle_audit_list(_check(namespace=NS, **fields))
    assert e.value.code == "AUTH_INSUFFICIENT"
    assert not ch.calls


@pytest.mark.parametrize("verdict", [None, False])
async def test_an_unread_admin_check_is_the_servers_refusal(
    verdict: bool | None, monkeypatch: pytest.MonkeyPatch, ch: RecordingCH
) -> None:
    """Fails when a check refused because the admin grant could not be read counts as
    the caller's error, or when a refusal the grant decided counts as the server's."""
    from server.auth import fail_closed

    async def reach(*_: Any, **__: Any) -> bool | None:
        return verdict

    monkeypatch.setattr(authz, "row_reach", reach)
    request_work.begin()
    with pytest.raises(AuthInsufficientError):
        await handler.handle_audit_list(_check(namespace=NS, document=DOC))
    assert fail_closed.answered_unverified() is (verdict is None)
    assert not ch.calls


async def test_a_day_reads_its_hashes_then_matches_them(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the day read is not bounded on the sorting key's `ts` an hour before the
    day, when it bounds `ts` above, or when its hashes do not reach the page read alone."""
    fake = RecordingCH().on("AS h", [{"h": "a" * 64}, {"h": "b" * 64}]).on("SELECT ts", [])
    fake.install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    out = await handler.handle_audit_list(_check(namespace=NS, **day))
    assert out.rows == [] and admin == [(ORG, NS, handler.Role.ADMIN)]
    [read] = fake.statements("AS h")
    sql = " ".join(read.sql.split())
    assert "ts >= toDateTime64('2026-11-03 23:00:00.000', 3, 'UTC')" in sql
    assert "ts <" not in sql and "ts <=" not in sql
    assert "JSONExtractString(subject, 'source') = {source:String}" in sql
    assert ">= toDateTime64('2026-11-04 00:00:00.000', 3, 'UTC')" in sql
    assert "< toDateTime64('2026-11-05 00:00:00.000', 3, 'UTC')" in sql
    assert read.params["types"] == ["knowledge.document.removed", "knowledge.document.deferred"]
    assert (read.params["source"], read.params["lim"]) == ("board-calls", 100)
    [page] = fake.statements("SELECT ts")
    assert page.params["doc_h"] == ["a" * 64, "b" * 64] and page.params["doc_u"] == []


async def test_a_day_with_no_document_reads_no_page(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an empty day skips the scope gate: a restricted namespace's read then
    leaves no `namespace.restricted_access` row."""
    import server.identity.app.restricted_access as restricted

    noted: list[dict[str, Any]] = []

    async def note(_auth: Any, **at: Any) -> None:
        noted.append(at)

    monkeypatch.setattr(restricted, "note_restricted_access", note)
    # The scope gate over the fixture's role check: it notes the namespace it admits the
    # caller on, and the transport writes the row once the handler has answered.
    monkeypatch.setattr(authz, "row_in_scope", _ROW_IN_SCOPE)
    fake = RecordingCH().on("AS h", []).install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    request_work.begin()
    out = await gates.handled(
        OPERATIONS_BY_NAME["audit.list"],
        _ADMIN,
        None,
        _check(namespace=NS, **day),
        transport="http",
    )
    assert out.rows == [] and out.next_cursor is None and out.document_sha256s == []
    assert len(fake.calls) == 1
    assert [(n["op"], n["namespace"]) for n in noted] == [("audit.list", NS)]


async def test_a_source_name_is_matched_as_stored(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the day read compares the name as typed: names are stored lower-case,
    so `Board-Calls` answered that no transcript of the day was deleted."""
    fake = RecordingCH().on("AS h", []).install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": " Board-Calls ", "document_day": date(2026, 11, 4)}
    await handler.handle_audit_list(_check(namespace=NS, **day))
    [read] = fake.statements("AS h")
    assert read.params["source"] == "board-calls"


async def test_the_answer_names_the_hashes_it_matched(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check does not answer the hashes the rows were matched on: a client
    then cannot tell which list of an exclusion call that excluded one document and let
    another back in names the one checked. A plain read answers null."""
    fake = RecordingCH().on("AS h", [{"h": "a" * 64}]).on("SELECT ts", [])
    fake.install(monkeypatch, "server.insights.app.audit")
    checked = await handler.handle_audit_list(_check(namespace=NS, document=DOC))
    assert checked.document_sha256s == [address_sha256(a) for a in document_addresses(DOC)]
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    by_day = await handler.handle_audit_list(_check(namespace=NS, **day))
    assert by_day.document_sha256s == ["a" * 64]
    plain = await handler.handle_audit_list(_check(namespace=NS))
    assert plain.model_dump() == {"rows": [], "next_cursor": None, "document_sha256s": None}


async def test_a_document_matches_every_row_kind_that_names_it(
    admin: list, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row kind that names a document is not matched: the ten event types,
    and the hash in `address_sha256`, `address_sha256s` or `released_sha256s`, or the
    address in `source_uri` or `source_uris`."""
    teams: list[str] = []

    async def no_teams(org: str, namespace: str) -> tuple[str, ...]:
        teams.append(namespace)
        return ()

    monkeypatch.setattr(sources, "slack_team_ids", no_teams)
    await handler.handle_audit_list(_check(namespace=NS, document=f"{DOC}?usp=sharing"))
    assert teams == []  # a Drive link reads no team
    [page] = ch.statements("FROM loom.audit_log")
    sql = " ".join(page.sql.split())
    for match in (
        "JSONExtractString(subject, 'address_sha256') IN {doc_h:Array(String)}",
        "hasAny(JSONExtract(subject, 'address_sha256s', 'Array(String)'), {doc_h:Array(String)})",
        "hasAny(JSONExtract(subject, 'released_sha256s', 'Array(String)'), {doc_h:Array(String)})",
        "JSONExtractString(subject, 'source_uri') IN {doc_u:Array(String)}",
        "hasAny(JSONExtract(subject, 'source_uris', 'Array(String)'), {doc_u:Array(String)})",
        "event_type IN {doc_events:Array(String)}",
    ):
        assert match in sql, match
    assert len(page.params["doc_events"]) == 10
    assert {"knowledge.document.rewritten", "erasure.hold_wait.finished"} <= set(
        page.params["doc_events"]
    )
    assert DOC in page.params["doc_u"]
    assert page.params["doc_h"] == [address_sha256(u) for u in page.params["doc_u"]]


async def test_a_permalink_matches_through_the_namespace_s_team_ids(
    admin: list, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the team ids are read more than once, or do not reach the candidates:
    a Slack link then matches none of a thread's removal rows."""
    reads: list[str] = []

    async def team(org: str, namespace: str) -> tuple[str, ...]:
        reads.append(namespace)
        return (TEAM,)

    monkeypatch.setattr(sources, "slack_team_ids", team)
    await handler.handle_audit_list(_check(namespace=NS, document=PERMALINK))
    assert reads == [NS]
    [page] = ch.statements("FROM loom.audit_log")
    thread = f"slack://{TEAM}/{CHANNEL}/1701234567.123456"
    day = f"slack://{TEAM}/{CHANNEL}/day/2023-11-29"
    assert {address_sha256(thread), address_sha256(day)} <= set(page.params["doc_h"])


async def test_team_ids_come_from_the_row_and_the_sync_state_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a leg reads only one place (an older build's rewrite empties the row's
    config and keeps the sync state's copy), names a kind (a Slack row written for an
    older build has `kind` empty), or reads the governance and exclusion rows."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    fake = RecordingCH().on("team_id", [{"team_id": TEAM}])
    assert await sources_store.slack_team_ids(ORG, NS, ch=fake) == (TEAM,)
    [read] = fake.calls
    sql = " ".join(read.sql.split())
    assert "JSONExtractString(config_json, 'team_id')" in sql
    assert "FROM loom.knowledge_sources FINAL" in sql
    assert "JSONExtractString(detail, 'slack_config', 'team_id')" in sql
    assert "FROM loom.code_index_state FINAL" in sql
    assert sql.count("org = {org:String} AND namespace = {ns:String}") == 2
    assert "startsWith(state_key, {p:String})" in sql and read.params["p"] == "knowledge_source:"
    assert "kind" not in sql.replace("source_kind", "")
    assert read.params["lim"] == 20


async def test_in_postgres_mode_the_source_rows_and_sync_state_copies_are_read_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source rows are the Postgres registry's, every one active or removed:
    ClickHouse's registry table is not written in that mode."""
    from server.core import pg, pg_cursors
    from server.knowledge.store import pg_sources

    monkeypatch.setattr(pg, "enabled", lambda: True)

    async def done(record: str) -> None:
        return None

    async def configs(org: str, namespace: str) -> list[str]:
        assert (org, namespace) == (ORG, NS)
        return [f'{{"team_id": "{TEAM}"}}', "{}", "not json"]

    async def details(consumer: str, org: str, namespace: str) -> list[str]:
        assert (consumer, org, namespace) == ("knowledge_source", ORG, NS)
        return ['{"slack_config": {"team_id": "T0999WXYZ"}}', "{}", "not json"]

    monkeypatch.setattr(pg_cursors, "require_done", done)
    monkeypatch.setattr(pg_sources, "configs", configs)
    monkeypatch.setattr(pg_cursors, "details", details)
    fake = RecordingCH()
    assert await sources_store.slack_team_ids(ORG, NS, ch=fake) == (TEAM, "T0999WXYZ")
    assert fake.calls == []


def test_the_store_matches_the_ten_event_types() -> None:
    assert audit_store.DOCUMENT_EVENTS == (
        "knowledge.delete",
        "knowledge.bulk_delete",
        "knowledge.move",
        "knowledge.restore",
        "knowledge.source.exclude",
        "knowledge.document.removed",
        "knowledge.document.deferred",
        "knowledge.document.purged",
        "knowledge.document.rewritten",
        "erasure.hold_wait.finished",
    )
