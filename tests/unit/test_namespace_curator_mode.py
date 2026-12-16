"""A namespace's curator mode on the registry row: `namespace.register` keeps the stored
mode when the call omits it, `namespace.get` and `namespace.list` serve the stored word
(`off` for a row that never set one, and a mode this build does not know as it is), the
row a register writes is refused when it holds a mode other than `off` where no pass may
read, and the constant a fleet gate reads names the migration that adds the column."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as WireError

from server.core.errors import ValidationError
from server.identity.api.models import (
    NamespaceGetInput,
    NamespaceListInput,
    NamespaceRegisterInput,
)
from server.identity.app import namespace as h
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.memory.domain import curator

NOW = datetime(2026, 9, 28, 12, 0, 0)
# A mode a newer build stores and this one does not accept on a write.
NEWER = "later"


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    """The row a register writes over `existing`, a stored row's columns or None for a
    fresh namespace."""
    inp = NamespaceRegisterInput(org="o", **{"namespace": "n", "owner_email": "o@x", **kw})
    stored = None if existing is None else {"conversation_logging_enabled": False, **existing}
    return h.registry_row(inp, stored, NOW)


def _stored(**over: Any) -> dict[str, Any]:
    """A registry row as the two reads select it."""
    return {
        "namespace": "n",
        "kind": "memory",
        "owner_email": "o@x",
        "description": "",
        "tags": [],
        "active": 1,
        "conflict_threshold": None,
        "classification": "standard",
        "created_at": NOW,
        "updated_at": NOW,
        **over,
    }


class _Reads:
    """A client that answers both reads with one row and has no write to call."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.statements: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.statements.append(sql)
        return dict(self.row)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append(sql)
        return [dict(self.row)]


async def _served(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> tuple[str, str]:
    """The mode `namespace.get` and `namespace.list` serve for `row`."""
    reads = _Reads(row)
    monkeypatch.setattr(h, "get_client", lambda: reads)

    async def _no_types(org: str, namespace: str) -> list[dict[str, Any]]:
        return []

    async def _no_guide(org: str, namespaces: list[str]) -> dict[str, Any]:
        return {}

    async def _every_collection(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def _no_rules(org: str, namespace: str) -> DocumentRulesOut:
        return DocumentRulesOut(namespace=namespace)

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", _no_types)
    monkeypatch.setattr(h.document_rules, "served_of", _no_rules)
    monkeypatch.setattr(h.namespace_guides, "summaries", _no_guide)
    monkeypatch.setattr("server.auth.context.collection_clause", _every_collection)
    got = await h.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
    listed = await h.handle_namespace_list(NamespaceListInput(org="o"))
    assert all("curator_mode" in sql for sql in reads.statements), reads.statements
    return str(got.curator_mode), listed.rows[0].curator_mode


def test_none_keeps_the_stored_mode() -> None:
    assert _row({"curator_mode": "findings"})["curator_mode"] == "findings"
    # A sent mode wins in both directions, and `off` is stored as the word sent.
    assert _row({"curator_mode": "findings"}, curator_mode="off")["curator_mode"] == "off"
    assert _row({"curator_mode": "off"}, curator_mode="findings")["curator_mode"] == "findings"
    # A fresh row stores the column's default, which reads as off.
    assert _row(None)["curator_mode"] == ""
    assert _row(None, curator_mode="findings")["curator_mode"] == "findings"


@pytest.mark.parametrize("never_set", ["", None])
async def test_a_row_without_the_column_reads_off(
    monkeypatch: pytest.MonkeyPatch, never_set: str | None
) -> None:
    assert curator.stored_mode(never_set) == "off"
    assert await _served(monkeypatch, _stored(curator_mode=never_set)) == ("off", "off")
    # A row selected without the column at all reads the same.
    assert await _served(monkeypatch, _stored()) == ("off", "off")


@pytest.mark.parametrize("unknown", [NEWER, "", "on", "FINDINGS"])
def test_an_unknown_mode_is_refused(unknown: str) -> None:
    with pytest.raises(WireError) as refused:
        NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", curator_mode=unknown)
    assert [e["loc"] for e in refused.value.errors()] == [("curator_mode",)]


async def test_get_and_list_serve_a_stored_mode_this_build_does_not_know(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `_Reads` has no insert: a read that rewrote the value would raise.
    assert await _served(monkeypatch, _stored(curator_mode=NEWER)) == (NEWER, NEWER)
    assert await _served(monkeypatch, _stored(curator_mode="findings")) == ("findings", "findings")


def test_a_register_without_the_field_keeps_an_unknown_stored_mode() -> None:
    assert _row({"curator_mode": NEWER})["curator_mode"] == NEWER
    assert _row({"curator_mode": NEWER}, description="changed")["curator_mode"] == NEWER


def _refusal(existing: dict[str, Any] | None, **kw: Any) -> str | None:
    """The code the row a register writes over `existing` is refused with, None when it
    is taken."""
    try:
        h.refuse_curator_mode(_row(existing, **kw))
    except ValidationError as refused:
        return str(refused.to_detail()["code"])
    return None


FINDINGS = {"curator_mode": "findings"}
# A shared memory namespace that stores a mode.
SHARED = {"kind": "memory", "owner_email": "o@x", "curator_mode": "findings"}
# A namespace claimed at signup, whose row names the namespace itself as its owner,
# soft-deleted since.
DELETED_CLAIM = {"kind": "memory", "owner_email": "n", "active": False}


@pytest.mark.parametrize(
    ("existing", "call", "code"),
    [
        # The mode the call sends, on a stored row and on a namespace's first.
        (None, FINDINGS, None),
        ({"kind": "memory"}, FINDINGS, None),
        ({"kind": "code"}, FINDINGS, "VALIDATION_FAILED"),
        (None, {**FINDINGS, "kind": "code"}, "VALIDATION_FAILED"),
        (None, {**FINDINGS, "namespace": "personal-alice"}, "PERSONAL_NAMESPACE"),
        ({"owner_email": "n"}, {**FINDINGS, "owner_email": "n"}, "PERSONAL_NAMESPACE"),
        # A first row that names the namespace its owner: no stored row says so yet.
        (None, {**FINDINGS, "owner_email": "n"}, "PERSONAL_NAMESPACE"),
        # A soft-deleted claim, reactivated by the call or left for a restore to reactivate.
        (DELETED_CLAIM, {**FINDINGS, "owner_email": "n", "active": True}, "PERSONAL_NAMESPACE"),
        (DELETED_CLAIM, {**FINDINGS, "owner_email": "n"}, "PERSONAL_NAMESPACE"),
        # A stored mode the call omits, with what the call makes of the namespace.
        (SHARED, {}, None),
        (SHARED, {"description": "changed"}, None),
        (SHARED, {"kind": "code"}, "VALIDATION_FAILED"),
        (SHARED, {"traffic_class": "bench"}, "VALIDATION_FAILED"),
        (SHARED, {"owner_email": "n"}, "PERSONAL_NAMESPACE"),
        # A stored mode this build does not know is a mode other than `off`.
        ({**SHARED, "curator_mode": NEWER}, {}, None),
        ({**SHARED, "curator_mode": NEWER}, {"kind": "code"}, "VALIDATION_FAILED"),
    ],
)
def test_a_mode_is_refused_on_the_row_the_call_writes(
    existing: dict[str, Any] | None, call: dict[str, Any], code: str | None
) -> None:
    assert _refusal(existing, **call) == code


def test_off_is_taken_everywhere() -> None:
    # Sent, or never set: on a person's own namespace, by its name and by its claim, and
    # on a namespace of another kind.
    for call in ({"curator_mode": "off"}, {}):
        assert _refusal(None, namespace="personal-alice", **call) is None
        assert _refusal(None, owner_email="n", **call) is None
        assert _refusal(DELETED_CLAIM, owner_email="n", active=True, **call) is None
        assert _refusal({"kind": "code"}, **call) is None
        assert _refusal(None, kind="code", **call) is None
    # The call that changes what the namespace is turns a stored mode off with it.
    assert _refusal(SHARED, kind="code", curator_mode="off") is None
    assert _refusal(SHARED, traffic_class="bench", curator_mode="off") is None
    assert _refusal(SHARED, owner_email="n", curator_mode="off") is None


def test_assist_says_it_sends_missing_report_text() -> None:
    """Fails when a copy of the sentence of what `assist` sends leaves out the text of
    open missing-knowledge reports or its cut: an admin who sets the mode would consent
    to less than the pass sends. The field's description is built from the constant;
    the command's help and the dashboard's control are written out."""
    clause = "the text of open missing-knowledge reports, cut to 600 characters"
    assert curator.REPORT_QUESTION_CHARS == 600
    assert clause in curator.ASSIST_SENDS
    # The clause is a list item between the questions and the passages that answer both.
    asked = curator.ASSIST_SENDS.index("the questions people keep asking")
    answered = curator.ASSIST_SENDS.index("the passages of its shared documents")
    assert asked < curator.ASSIST_SENDS.index(clause) < answered
    described = NamespaceRegisterInput.model_fields["curator_mode"].description or ""
    assert f"{curator.MODEL_SCOPE}: {curator.ASSIST_SENDS}." in described
    assert "or to an open missing-knowledge report, from a shared document" in described
    root = Path(__file__).resolve().parents[2]
    for copy in (
        "sdk/python/loom/cli_curator.py",
        "frontend/src/flows/NamespaceCuratorControl.tsx",
        "docs/architecture/curator.md",
    ):
        assert clause in (root / copy).read_text(encoding="utf-8"), copy


def test_the_fleet_constant_names_the_migration_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    adds = re.compile(r"ADD COLUMN IF NOT EXISTS `curator_mode`")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if adds.search(f.read_text())]
    assert files == [f"{curator.CURATOR_MODE_MIGRATION:03d}_namespace_curator_mode.sql"]
