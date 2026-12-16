"""The three repository group ops as declared: who the transport lets through, what is
audited, which budgets they carry, and what an audit row records."""

from __future__ import annotations

import pytest

from server.code.api.models_repo_groups import CodeRepoGroupDeleteInput, CodeRepoGroupSetInput
from server.code.app.repo_groups import group_audit_namespace, group_audit_subject
from server.observability.audit import digest
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS

_OPS = ("code.repo_group.list", "code.repo_group.set", "code.repo_group.delete")


@pytest.mark.parametrize("name", _OPS)
def test_each_op_is_gated_by_its_handler(name: str) -> None:
    """The transport checks a role alone: list gates each member for its caller, an
    edit needs admin on every member. A scoped token passes with its best role."""
    op = OPERATIONS_BY_NAME[name]
    assert op.required_role is Role.VIEWER
    assert op.skip_namespace_authz and op.deployment_scoped and not op.row_scoped
    assert op.idempotent and op.maturity == "experimental"
    assert name in OP_BUDGETS_P99_MS


def test_the_edits_are_audited_and_the_list_is_not() -> None:
    assert not OPERATIONS_BY_NAME["code.repo_group.list"].audit
    for name in _OPS[1:]:
        op = OPERATIONS_BY_NAME[name]
        # audit=True already says the op writes
        assert op.audit and not op.writes
        assert op.audit_subject is group_audit_subject
        assert op.audit_namespace is group_audit_namespace


def _set_response(**over: object) -> dict:
    group = {"repo_group": "checkout", "members": ["orders", "billing"], "version": 42}
    return {"group": group, "created": True, "added": ["orders", "billing"], "removed": []} | over


def test_a_set_audit_row_names_the_group_and_digests_the_description() -> None:
    inp = CodeRepoGroupSetInput(
        org="acme", repo_group="checkout", members=["orders", "billing"], description="pay path"
    )
    row = group_audit_subject(inp, _set_response())
    assert row == {
        "org": "acme",
        "repo_group": "checkout",
        "members": ["billing", "orders"],
        "added": ["orders", "billing"],
        "removed": [],
        "created": True,
        "deleted": False,
        "version": 42,
        "description": digest("pay path"),
    }
    assert "pay path" not in str(row)
    # Filed under no member, so only a caller that reads the org whole reads it.
    assert group_audit_namespace(inp, _set_response()) == "-"


def test_a_set_without_a_description_records_none() -> None:
    inp = CodeRepoGroupSetInput(org="acme", repo_group="checkout", members=["orders", "billing"])
    assert "description" not in group_audit_subject(inp, _set_response())


def test_a_delete_audit_row_names_the_members_it_had(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_org", "acme")
    inp = CodeRepoGroupDeleteInput(repo_group="checkout")
    response = {"repo_group": "checkout", "deleted": True, "members": ["orders", "billing"]}
    row = group_audit_subject(inp, response)
    assert row["org"] == "acme" and row["deleted"] is True and row["created"] is False
    assert row["members"] == ["billing", "orders"] and row["version"] == 0
    assert group_audit_namespace(inp, response) == "-"
