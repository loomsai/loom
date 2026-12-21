"""Every governed rule that can widen names what makes the change again: a widening record
is a restore's audit event, and its `redo` is the op or route an operator runs to make the
change again after a restore drops it (`server/core/governance_fields.py`): a registered op,
or the HTTP route that makes it."""

from __future__ import annotations

import importlib

import pytest
from fastapi import APIRouter

from server.core import governance_fields as gf
from server.operations.registry import OPERATIONS_BY_NAME

RULES = {
    **{f"{table}.{name or 'row'}": rule for (table, name), rule in gf.GOVERNED_FIELDS.items()},
    **{f"setting {name}": rule for name, rule in gf.GOVERNED_SETTINGS.items()},
    **{f"override {kind}": rule for kind, (_, rule) in gf.OVERRIDE_LIMITS.items()},
    **{f"quota {unit}": rule for unit, rule in gf.QUOTA_UNIT_RULES.items()},
}
# The routers that serve the HTTP routes a rule's redo may name.
_ROUTERS = (
    "server.auth.scim_routes",
    "server.identity.app.admin_account_routes",
    "server.identity.app.me_service_accounts",
    "server.identity.app.scim_groups",
    "server.insights.app.admin_routes",
)


@pytest.mark.parametrize("name", sorted(RULES))
def test_a_rule_that_can_widen_names_its_redo_or_why_it_has_none(name: str) -> None:
    rule = RULES[name]
    if rule.kind == "any_restrictive":  # every change restricts: nothing to make again
        assert not rule.redo and not rule.no_redo, name
        return
    assert bool(rule.redo) != bool(rule.no_redo), (
        f"{name} can widen: name the op or route that makes the change again in `redo`, "
        "or say in `no_redo` why none does"
    )


def test_every_redo_names_an_op_or_a_route() -> None:
    paths = {
        route.path
        for name in _ROUTERS
        for router in vars(importlib.import_module(name)).values()
        if isinstance(router, APIRouter)
        for route in router.routes
    }
    unknown = sorted(
        f"{name}: {rule.redo}"
        for name, rule in RULES.items()
        if rule.redo and rule.redo not in OPERATIONS_BY_NAME and rule.redo not in paths
    )
    assert not unknown, f"redo names neither an op nor a route: {unknown}"
