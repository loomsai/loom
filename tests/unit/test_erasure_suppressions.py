"""`erasure.suppressions_list` and `erasure.suppressions_remove` over the production
tables on clickhouse-local: entries newest first with what each kept out (from the
namespace's `speaker.suppressed` audit rows), Find by email by the email's hash, cursors
bound to the namespace and the email, the requester only where `saga_visible` admits the
caller, and a removal that writes the entry's next version so the suppressor no longer
applies it."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import context as auth_context
from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core.errors import NotFoundError, ValidationError
from server.erasure.api.models_speaker import (
    ErasureSuppressionsListInput,
    ErasureSuppressionsRemoveInput,
)
from server.erasure.app import speaker_entries, suppressions
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import ledger
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app import suppression
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.suppression import SUPPRESSED_EVENT
from server.observability.audit import audit_row
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "o"
NS = "eng"
MIRROR = "acl-0123456789abcdef01234567"
ANA = "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11"
BEN = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"
ANA_ENTRY = speaker_entries.entry_id_of(ANA, NS)
BEN_ENTRY = speaker_entries.entry_id_of(BEN, NS)
DEC_3 = datetime(2026, 12, 3, 10, 12)
DEC_5 = datetime(2026, 12, 5, 9, 0)


def _auth(roles: tuple[Role, ...] = (Role.ORG_ADMIN,)) -> AuthInfo:
    return AuthInfo(
        subject="dana@acme.com", org=ORG, namespaces=("*",), roles=roles, is_service_account=False
    )


def _entry(erasure_id: str, created_at: datetime, *, email: str, reference: str) -> dict[str, Any]:
    """One active entry as the saga's `speaker.suppress` writes it, at `created_at`, every
    column the release reads filled in."""
    return {
        "org": ORG,
        "namespace": NS,
        "entry_id": speaker_entries.entry_id_of(erasure_id, NS),
        "erasure_id": erasure_id,
        "reference": reference,
        "email_sha256": [person_hash(ORG, "email", email)],
        "slack_id_sha256": [person_hash(ORG, "slack_id", "T01:U02")],
        "name_sha256": [person_hash(ORG, "name", "Ana Ruiz")],
        "title_token_sha256": [person_hash(ORG, "name", "Ruiz")],
        "retitled_sha256": [address_sha256("zoom://m/2")],
        "selected": {address_sha256("slack://t/1"): ["a1", "b2"]},
        "kept_titles": [address_sha256("gdrive://f/4")],
        "decision_reach": [NS],
        "include_naming_decisions": 1,
        "retitle_later": 1,
        "uid_sha256": [person_hash(ORG, "uid", f"github:{email.partition('@')[0]}-dev")],
        "added_sha256": [address_sha256("gdrive://f/5")],
        "form_sha256": [person_hash(ORG, "form", email)],
        "unit_sha256": [address_sha256("slack://t/6")],
        "limited": 1,
        "counts": json.dumps({"emails": 1, "slack_user_ids": 0, "speaker_names": 1}),
        "state": "active",
        "created_at": created_at.isoformat(sep=" "),
        "version": 1,
    }


def _dropped(entry_id: str, uri: str, turns: int, at: datetime, *, ns: str = NS) -> dict[str, Any]:
    """A `speaker.suppressed` row as `suppression.audit_dropped` writes it."""
    subject = {
        "entry_id": entry_id,
        "erasure_id": ANA,
        "address_sha256": address_sha256(uri),
        "turns": turns,
        "comments": 0,
        "source_id": "src-1",
        "reason": "excluded: person",
    }
    return audit_row(SUPPRESSED_EVENT, ORG, ns, "process:sync", subject, ts=at)


async def _change_history_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The `speaker.suppressed` rows Ana's entry writes, by her login `ana-dev`, over two
    change-history passes of change 7, as each writer writes them: its history row, two
    of her review comments on it, then its item row."""
    from server.code.app.pr_keep_out import WORKER_ACTOR, KeepOut

    at = datetime(2026, 12, 8, 8, 0)
    rows: list[dict[str, Any]] = []

    async def emit_many(event: str, *, org: str, namespace: str, actor: str, **kw: Any) -> None:
        rows.extend(audit_row(event, org, namespace, actor, s, ts=at) for s in kw["subjects"])

    monkeypatch.setattr(suppression.audit, "emit_many", emit_many)
    ana = _entry(ANA, DEC_3, email="ana@acme.com", reference="PRIV-4411") | {"limited": 0}
    cfg = repo_config(
        org=ORG, namespace=NS, repo="acme/app", git_remote="https://github.com/acme/app.git"
    )
    entries = [speaker_entries.decode(ORG, ana)]
    keep = KeepOut(cfg, WORKER_ACTOR, suppression.Suppressor.of(ORG, entries))
    for _ in range(2):
        for table, written in (
            ("code_pr_history", [{"pr_number": 7, "author": "ana-dev", "title": "t"}]),
            ("code_pr_reviews", [{"pr_number": 7, "author": "ana-dev", "body": "b"}] * 2),
            ("code_gh_items", [{"number": 7, "is_pr": True, "author": "ana-dev", "title": "t"}]),
        ):
            await keep.blank(table, [dict(r) for r in written])
            await keep.audit()
    return rows


def _ledger(erasure_id: str, namespaces: list[str], *, days_ago: int = 1) -> dict[str, Any]:
    requested = (datetime.now(UTC) - timedelta(days=days_ago)).replace(microsecond=0, tzinfo=None)
    return {
        "id": erasure_id,
        "org": ORG,
        "scope_type": "speaker",
        "scope_value": json.dumps({"v": "speaker:v1", "namespaces": namespaces}),
        "requester": "human:dana@acme.com",
        "status": "completed",
        "requested_at": requested.isoformat(sep=" "),
        "version": 1,
    }


class _TypedCH(KeptCH):
    """KeptCH that reads each inserted row by its table's column types: inference cannot
    read an entry's `selected` Map."""

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: Any = None,
        *,
        required_columns: Any = frozenset(),
    ) -> None:
        database, name = table.split(".")
        described = await self.query_all(
            "SELECT name, type FROM system.columns WHERE database = {db:String}"
            " AND table = {t:String}",
            {"db": database, "t": name},
        )
        types = {r["name"]: r["type"] for r in described}
        for r in rows:
            cols = ", ".join(r)
            structure = ", ".join(f"{c} {types[c]}" for c in r).replace("'", "\\'")
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols}) SELECT {cols}"
                f" FROM format(JSONEachRow, '{structure}', $${data}$$)"
            )


@pytest.fixture
async def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Ana's entry (Dec 3) and Ben's (Dec 5), Ana's drops in three documents (one of them
    in the mirror), and both erasures' ledger rows; an org admin calls."""
    ch = _TypedCH(tmp_path, ddl("speaker_suppressions"), ddl("audit_log"), ddl("erasure_requests"))
    await ch.insert(
        store.TABLE,
        [
            _entry(ANA, DEC_3, email="ana@acme.com", reference="PRIV-4411"),
            _entry(BEN, DEC_5, email="ben@acme.com", reference=""),
        ],
    )
    await ch.insert(
        "loom.audit_log",
        [
            # The same thread written three times: counted once, at its largest drop.
            _dropped(ANA_ENTRY, "slack://t/1", 3, datetime(2026, 12, 4, 8, 0)),
            _dropped(ANA_ENTRY, "slack://t/1", 4, datetime(2026, 12, 6, 8, 0)),
            _dropped(ANA_ENTRY, "slack://t/1", 4, datetime(2026, 12, 7, 8, 0)),
            _dropped(ANA_ENTRY, "zoom://m/2", 2, datetime(2026, 12, 9, 8, 0)),
            # A mirrored source's copy: filed under the mirror, counted for nobody.
            _dropped(ANA_ENTRY, "gdrive://f/3", 9, datetime(2026, 12, 10, 8, 0), ns=MIRROR),
            *await _change_history_rows(monkeypatch),
        ],
    )
    await ch.insert("loom.erasure_requests", [_ledger(ANA, [NS]), _ledger(BEN, [NS, "vault"])])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(auth_context, "current_auth", _auth)

    async def _hidden(org: str) -> list[str]:
        return ["vault"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return []

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(sharing, "readable", _readable)
    return ch


async def _list(**kw: Any) -> Any:
    return await suppressions.handle_erasure_suppressions_list(
        ErasureSuppressionsListInput(org=ORG, namespace=kw.pop("namespace", NS), **kw)
    )


async def _remove(entry_id: str, confirm: str) -> Any:
    return await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(org=ORG, namespace=NS, entry_id=entry_id, confirm=confirm)
    )


async def test_entries_are_listed_newest_first_with_what_each_kept_out(kept: KeptCH) -> None:
    out = await _list()
    assert [e.entry_id for e in out.entries] == [BEN_ENTRY, ANA_ENTRY]
    assert out.next_cursor is None
    ben, ana = out.entries
    assert (ben.turns_dropped, ben.documents_dropped, ben.last_dropped_at) == (0, 0, None)
    assert (ana.erasure_id, ana.reference, ana.created_at.replace(tzinfo=None)) == (
        ANA,
        "PRIV-4411",
        DEC_3,
    )
    assert ana.identifiers.model_dump() == {
        "emails": 1,
        "slack_user_ids": 0,
        "speaker_names": 1,
        "upstream_ids": 1,
    }
    assert ana.retitle_later is True
    # 3, 4, 4 for the thread and 2 for the meeting; the mirror's 9 is not the namespace's.
    # Change 7 over two passes: its own text once (history and item rows) and two review
    # comments, in no document.
    assert (ana.turns_dropped, ana.comments_dropped, ana.documents_dropped) == (6, 3, 2)
    assert ana.last_dropped_at is not None
    assert ana.last_dropped_at.replace(tzinfo=None) == datetime(2026, 12, 9, 8, 0)
    # No hash of the person is answered.
    answered = out.model_dump_json()
    assert person_hash(ORG, "email", "ana@acme.com") not in answered
    assert person_hash(ORG, "uid", "github:ana-dev") not in answered


async def test_a_page_ends_with_a_cursor_that_reads_the_next_one(kept: KeptCH) -> None:
    first = await _list(limit=1)
    assert [e.entry_id for e in first.entries] == [BEN_ENTRY]
    assert first.next_cursor
    second = await _list(limit=1, cursor=first.next_cursor)
    assert [e.entry_id for e in second.entries] == [ANA_ENTRY]
    assert second.next_cursor is None


async def test_a_cursor_pages_no_other_namespace_or_email(kept: KeptCH) -> None:
    first = await _list(limit=1)
    with pytest.raises(ValidationError) as other_ns:
        await _list(namespace="ops", limit=1, cursor=first.next_cursor)
    assert other_ns.value.code == "VALIDATION_FAILED"
    with pytest.raises(ValidationError):
        await _list(limit=1, cursor=first.next_cursor, person_email="ben@acme.com")


async def test_find_by_email_lists_the_entry_whose_emails_hold_its_hash(kept: KeptCH) -> None:
    out = await _list(person_email="Ana@Acme.com")
    assert [e.entry_id for e in out.entries] == [ANA_ENTRY]
    assert (await _list(person_email="carol@acme.com")).entries == []


def test_an_email_without_an_at_sign_is_refused() -> None:
    with pytest.raises(pydantic.ValidationError, match="person_email"):
        ErasureSuppressionsListInput(org=ORG, namespace=NS, person_email="ana")


async def test_the_requester_is_served_only_where_the_caller_reads_the_erasure(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[list[str]] = []
    real = ledger.speaker_requesters

    async def _spy(org: str, ids: list[str], **kw: Any) -> Any:
        reads.append(list(ids))
        return await real(org, ids, **kw)

    views: list[str] = []

    async def _hidden(org: str) -> list[str]:
        views.append(org)
        return ["vault"]

    monkeypatch.setattr(ledger, "speaker_requesters", _spy)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    out = {e.entry_id: e for e in (await _list()).entries}
    # One ledger read, and one view read for the page's two scopes.
    assert reads == [sorted([ANA, BEN])]
    assert views == [ORG]
    assert out[ANA_ENTRY].requester == "human:dana@acme.com"
    # Ben's erasure also names a restricted namespace hidden from the caller: the entry
    # is listed, its requester is not.
    assert out[BEN_ENTRY].requester == ""


async def test_no_requester_once_the_erasures_record_is_past_the_ledgers_days(
    kept: KeptCH,
) -> None:
    await kept.execute("TRUNCATE TABLE loom.erasure_requests")
    await kept.insert("loom.erasure_requests", [_ledger(ANA, [NS], days_ago=100)])
    out = {e.entry_id: e for e in (await _list()).entries}
    assert out[ANA_ENTRY].requester == ""


async def test_remove_without_the_typed_id_writes_nothing(kept: KeptCH) -> None:
    with pytest.raises(ValidationError) as refused:
        await _remove(ANA_ENTRY, "")
    assert refused.value.to_detail()["code"] == "CONFIRM_REQUIRED"
    assert refused.value.message == (
        f"{suppressions.RETURNS} Type the entry id in confirm to remove it."
    )
    row = await store.entry(ORG, NS, ANA_ENTRY)
    assert row is not None and row["state"] == "active"


async def test_remove_of_an_unknown_entry_is_not_found(kept: KeptCH) -> None:
    unknown = speaker_entries.entry_id_of(str(uuid.uuid4()), NS)
    with pytest.raises(NotFoundError) as missing:
        await _remove(unknown, unknown)
    assert missing.value.code == "RESOURCE_NOT_FOUND"


async def test_remove_writes_the_next_version_and_the_suppressor_drops_the_entry(
    kept: KeptCH,
) -> None:
    read = f"SELECT * FROM {store.TABLE} FINAL WHERE entry_id = {{id:String}}"
    [before] = await kept.query_all(read, {"id": ANA_ENTRY})
    out = await _remove(ANA_ENTRY, ANA_ENTRY)
    assert (out.removed, out.returns) == (True, suppressions.RETURNS)
    [row] = await kept.query_all(read, {"id": ANA_ENTRY})
    assert (row["state"], row["removed_by"]) == ("removed", "human:dana@acme.com")
    assert row["removed_at"] is not None and row["version"] > before["version"]
    # Every other column, one added later included, is the entry's: a release on a legal
    # hold still reads the labels it erases and whether naming decisions go.
    unchanged = row.keys() - {"state", "removed_by", "removed_at", "version"}
    assert {c: row[c] for c in unchanged} == {c: before[c] for c in unchanged}
    assert before["selected"] and before["include_naming_decisions"] == 1
    assert [e.entry_id for e in (await _list()).entries] == [BEN_ENTRY]
    # The rows the suppressor decodes (`speaker_entries.active_entries`, faked in conftest).
    assert [r["entry_id"] for r in await store.active_entries(ORG, NS, limit=10)] == [BEN_ENTRY]
    again = await _remove(ANA_ENTRY, ANA_ENTRY)
    assert (again.removed, again.returns) == (False, suppressions.RETURNS)


async def test_a_writes_content_test_reads_only_the_active_entries_that_erased_its_address(
    kept: KeptCH,
) -> None:
    """`entries_erased_whole_at`, the one read a write that applies no suppressor makes (a
    worker's put, a move, an upload): the active entries whose `added_sha256` holds the
    address, in creation order, and none once an entry is removed."""
    at = address_sha256("gdrive://f/5")

    async def erased(address: str, ns: str = NS) -> list[str]:
        rows = await store.entries_erased_whole_at(ORG, ns, address, limit=10)
        return [r["entry_id"] for r in rows]

    assert await erased(at) == [ANA_ENTRY, BEN_ENTRY]
    assert await erased(address_sha256("gdrive://f/6")) == []
    assert await erased(at, "vault") == []
    await _remove(ANA_ENTRY, ANA_ENTRY)
    assert await erased(at) == [BEN_ENTRY]
