"""Cell action models and admission refuse authority that cannot name a fresh bot."""

from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest

from server.core.cell_identity import IDENTITY_BYTES
from server.memory.app.blacklist_guard import REGEX_PROGRAM_PER_SCOPE

ACTION_PATHS = [
    "capabilities",
    "settings_list",
    "settings_set",
    "settings_history",
    "signing_keys_list",
    "signing_keys_rotate",
    "signing_keys_retire",
    "subject_revoke",
]


def _context() -> dict[str, Any]:
    return {
        "version": 1,
        "expected_cell": "alpha",
        "expected_deployment_id": "deploy-alpha",
        "expected_bot": "automation-alpha",
        "run_id": "a046002d-c888-4b54-852b-167f1cb8a443",
        "attempt": 1,
        "command_digest": "1" * 64,
    }


def test_typed_inputs_keep_the_raw_setting_and_exact_global_subject() -> None:
    models = importlib.import_module("server.insights.api.models_cell_admin")
    setting = models.CellSettingsSetInput.model_validate(
        {
            "context": _context(),
            "name": "memory_ask_recency_weight",
            "value": "0.25",
            "clear": False,
            "expected": None,
        }
    )
    subject = models.CellSubjectRevokeInput.model_validate(
        {"context": _context(), "subject": "sa:worker", "reason": "retire"}
    )
    assert setting.value == "0.25" and setting.clear is False
    assert subject.subject == "sa:worker" and subject.reason == "retire"


@pytest.mark.parametrize("action", ACTION_PATHS)
async def test_authoff_cannot_admit_cell_administration(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI

    from server.settings import settings

    routes = importlib.import_module("server.insights.app.cell_admin_routes")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    app = FastAPI()
    app.include_router(routes.cell_admin_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cell.example.com"
    ) as client:
        response = await client.post(f"/v1/admin/cell.{action}", json={})
    # Authority is decided before malformed body validation or store/business work.
    assert response.status_code == 403


@pytest.mark.parametrize(
    "fields,expected_status",
    [
        ({"service_account": False}, 403),
        ({"subject": "person@example.com"}, 403),
        ({"creator": "person@example.com"}, 403),
        ({"agent_principal": "agent:worker"}, 403),
        ({"ns_roles": (("work", "admin"),)}, 403),
        ({"namespaces": ("work",)}, 403),
        ({"impersonated_by": "person@example.com"}, 403),
        ({}, 422),
    ],
    ids=[
        "human",
        "subject",
        "delegated",
        "agent",
        "scoped-role",
        "namespace",
        "impersonated",
        "healthy",
    ],
)
async def test_verified_platform_role_does_not_replace_the_positive_bot_guard(
    fields: dict[str, Any],
    expected_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI

    from server.insights.app import cell_admin_auth
    from server.settings import settings
    from tests.unit.principals import principal

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    routes = importlib.import_module("server.insights.app.cell_admin_routes")
    options = {
        "subject": "sa:automation-alpha",
        "namespaces": (),
        "token_id": "automation-token",
        **fields,
    }
    auth = principal("platform_admin", **options)

    async def verified_admin(request: Any) -> Any:
        return auth

    monkeypatch.setattr(cell_admin_auth, "require_admin", verified_admin)
    app = FastAPI()
    app.include_router(routes.cell_admin_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cell.example.com"
    ) as client:
        response = await client.post("/v1/admin/cell.settings_set", json={})
    assert response.status_code == expected_status


@pytest.mark.parametrize(
    "extra", ["org", "namespace", "actor", "function", "url", "issued_before", "expires_at", "scim"]
)
def test_global_subject_input_cannot_be_widened_or_restore_access(extra: str) -> None:
    from pydantic import ValidationError

    models = importlib.import_module("server.insights.api.models_cell_admin")
    with pytest.raises(ValidationError):
        models.CellSubjectRevokeInput.model_validate(
            {"context": _context(), "subject": "sa:worker", "reason": "retire", extra: "unexpected"}
        )


@pytest.mark.parametrize(
    "subject",
    ["", "acme/user:member", "sa:bad\x00key", "s" * 513, " user:abc", "everyone ", "sa:x "],
)
def test_global_subject_input_rejects_ambiguous_or_oversized_subjects(subject: str) -> None:
    from pydantic import ValidationError

    models = importlib.import_module("server.insights.api.models_cell_admin")
    with pytest.raises(ValidationError):
        models.CellSubjectRevokeInput.model_validate({"context": _context(), "subject": subject})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_nested_nonfinite_setting_input_refuses_before_business_coercion(bad: float) -> None:
    from pydantic import ValidationError

    models = importlib.import_module("server.insights.api.models_cell_admin")
    with pytest.raises(ValidationError):
        models.CellSettingsSetInput.model_validate(
            {
                "context": _context(),
                "name": "memory_ask_recency_weight",
                "value": {"nested": [bad]},
                "clear": False,
            }
        )


def test_a_rate_override_below_one_token_is_refused() -> None:
    """A call costs one token: a smaller burst would refuse every call."""
    from pydantic import ValidationError

    models = importlib.import_module("server.insights.api.models_cell_admin")
    body = {"context": _context(), "namespace": "work", "op_class": "memory", "rate": 1.0}
    with pytest.raises(ValidationError):
        models.CellRatelimitNamespaceSetInput.model_validate({**body, "capacity": 0.5})
    one = models.CellRatelimitNamespaceSetInput.model_validate({**body, "capacity": 1})
    assert one.capacity == 1


_SETTING = {"name": "memory_ask_recency_weight", "value": "0.25", "clear": False, "expected": None}


@pytest.mark.parametrize(
    ("action", "arguments", "secret", "held"),
    [
        ("settings_set", {**_SETTING, "name": "no_such_setting"}, False, 0),
        ("settings_set", {**_SETTING, "name": "web_workers", "value": 2}, False, 0),
        ("settings_set", _SETTING, True, 0),
        ("settings_set", {**_SETTING, "value": "not-a-number"}, False, 0),
        ("settings_history", {"name": "no_such_setting", "limit": 50}, False, 0),
        (
            "ratelimit_namespace_set",
            {"namespace": "work", "op_class": "no_such_class", "capacity": 1.0, "rate": 1.0},
            False,
            0,
        ),
        ("budget_set", {"op": "no.such_op", "budget_ms": 10}, False, 0),
        *[
            ("subject_revoke", {"subject": subject, "reason": ""}, False, 0)
            for subject in ("everyone", "user:alice", "group:x", "acme/group:x", "acme/USER:bob")
        ],
        (
            "blacklist_global_add",
            {
                "pattern_id": "6f1c2b9e-4a3d-4f8e-9b7a-2c5d8e1f0a3b",
                "pattern": "(?<=a)b",
                "pattern_type": "regex",
                "reason": "",
            },
            False,
            0,
        ),
        (
            "blacklist_global_add",
            {
                "pattern_id": "6f1c2b9e-4a3d-4f8e-9b7a-2c5d8e1f0a3b",
                "pattern": "a+b",
                "pattern_type": "regex",
                "reason": "",
            },
            False,
            REGEX_PROGRAM_PER_SCOPE,
        ),
    ],
    ids=[
        "unknown-setting",
        "startup-setting",
        "secret-setting",
        "invalid-value",
        "unknown-history-setting",
        "unknown-rate-class",
        "unknown-operation",
        "bare-everyone",
        "bare-user",
        "bare-group",
        "org-group",
        "uppercase-end-user",
        "invalid-regex",
        "regex-past-budget",
    ],
)
async def test_an_invalid_argument_refuses_before_the_started_audit(
    action: str,
    arguments: dict[str, Any],
    secret: bool,
    held: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from server.cli import cell_each_http
    from server.core.hashing import sha256_value
    from server.insights.app import cell_admin_routes as routes
    from server.insights.app.cell_admin_auth import (
        AutomationBinding,
        VerifiedCellAdmin,
        require_cell_admin,
    )
    from server.memory.app import blacklist
    from tests.unit.principals import principal

    auth = principal("platform_admin", namespaces=(), subject="sa:automation-alpha")
    verified = VerifiedCellAdmin(
        auth, AutomationBinding("alpha", "deploy-alpha", "automation-alpha", "A" * 43)
    )
    monkeypatch.setattr(routes, "verify_automation", AsyncMock(return_value=verified))
    monkeypatch.setattr(routes.actions, "is_secret_field", lambda name: secret)
    # The RE2 instructions the global scope's regexes already hold.
    monkeypatch.setattr(blacklist, "scope_program", AsyncMock(return_value=held))
    business = AsyncMock(side_effect=AssertionError("business reached"))
    audit = AsyncMock(side_effect=AssertionError("audit reached"))
    owner = routes.security_actions if hasattr(routes.security_actions, action) else routes.actions
    monkeypatch.setattr(owner, action, business)
    monkeypatch.setattr(routes.audit, "emit_strict", audit)
    context = {
        **_context(),
        "command_digest": sha256_value({"action": action, "arguments": arguments}),
    }
    app = FastAPI()
    app.include_router(routes.cell_admin_router)
    app.dependency_overrides[require_cell_admin] = lambda: auth
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cell.example"
    ) as client:
        response = await client.post(
            "/v1/admin/cell." + action, json={"context": context, **arguments}
        )
    answer = response.json()
    assert response.status_code == 422
    assert answer["status"] == "refused" and answer["phase"] == "before_business"
    assert answer["code"] == "invalid_arguments"
    assert answer["code"] in cell_each_http._REFUSAL_CODES
    business.assert_not_awaited()
    audit.assert_not_awaited()


async def test_a_global_regex_within_the_program_budget_passes_the_argument_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from server.insights.app import cell_admin_actions as actions
    from server.memory.app import blacklist

    held = AsyncMock(return_value=0)
    monkeypatch.setattr(blacklist, "scope_program", held)
    models = importlib.import_module("server.insights.api.models_cell_admin")
    body = models.CellBlacklistGlobalAddInput.model_validate(
        {
            "context": _context(),
            "pattern_id": "6f1c2b9e-4a3d-4f8e-9b7a-2c5d8e1f0a3b",
            "pattern": "a+b",
            "pattern_type": "regex",
            "reason": "",
        }
    )
    await actions.check_arguments(body)
    held.assert_awaited_once_with("global", "*", "*")


async def test_a_setting_the_state_in_force_refuses_is_refused_before_the_started_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The argument check judges a change with the overrides stored now, as the change does,
    so a value the settings in force refuse is a refusal, not an unsettled outcome."""
    from fastapi import HTTPException

    from server.core import runtime_overrides as ro
    from server.core import settings_overrides as so
    from server.insights.app import cell_admin_actions as actions
    from server.settings import settings

    stored: dict[tuple[str, ...], Any] = {}

    async def load(*, ch: Any = None) -> ro.Snapshot:
        return {so.KIND: dict(stored)}

    monkeypatch.setattr(ro, "load", load)
    for state in ("_applied", "_started_with"):
        monkeypatch.setattr(so, state, {})
    monkeypatch.setattr(so, "_warned", set())
    for name in ("assistant_provider", "assistant_model"):
        monkeypatch.setattr(settings, name, "")
    models = importlib.import_module("server.insights.api.models_cell_admin")

    def body(**arguments: Any) -> Any:
        return models.CellSettingsSetInput.model_validate({"context": _context(), **arguments})

    async def refused(**arguments: Any) -> None:
        with pytest.raises(HTTPException) as refusal:
            await actions.check_arguments(body(**arguments))
        assert refusal.value.status_code == 422
        assert refusal.value.detail == {"code": "invalid_arguments"}

    await refused(name="assistant_provider", value="local")  # needs a model
    await refused(name="assistant_provider", value="no-such-provider")
    await refused(name="assistant_model", clear=True)  # no override to reset
    stored.update({("assistant_model",): "qwen3:4b", ("assistant_provider",): "local"})
    await actions.check_arguments(body(name="assistant_provider", value="openai"))
    await refused(name="assistant_model", clear=True)  # the provider still needs it
    await actions.check_arguments(body(name="assistant_provider", clear=True))


async def test_a_rate_override_for_a_namespace_past_the_bound_is_refused_before_the_started_audit() -> (
    None
):
    """An install names a namespace of at most 128 characters, as `/v1/admin/ratelimit.set`
    asks of it, so its refusal is certified, not an unsettled outcome. A clear asks no
    bound: an override stored under a longer name can still be removed."""
    from fastapi import HTTPException

    from server.insights.app import cell_admin_actions as actions

    models = importlib.import_module("server.insights.api.models_cell_admin")

    def body(**arguments: Any) -> Any:
        return models.CellRatelimitNamespaceSetInput.model_validate(
            {"context": _context(), "op_class": "memory", **arguments}
        )

    with pytest.raises(HTTPException) as refusal:
        await actions.check_arguments(body(namespace="n" * 129, capacity=5, rate=1.0))
    assert refusal.value.status_code == 422
    assert refusal.value.detail == {"code": "invalid_arguments"}
    await actions.check_arguments(body(namespace="n" * 128, capacity=5, rate=1.0))
    await actions.check_arguments(body(namespace="n" * 129, clear=True))


def test_a_newer_defaulted_argument_keeps_the_digest_of_a_body_that_omits_it() -> None:
    from server.core.hashing import sha256_value
    from server.insights.app import cell_admin_routes as routes

    models = importlib.import_module("server.insights.api.models_cell_admin")

    class NewerListInput(models.CellBlacklistGlobalListInput):
        include_retired: bool = False

    arguments = {"limit": 50}
    context = {
        **_context(),
        "command_digest": sha256_value({"action": "blacklist_global_list", "arguments": arguments}),
    }
    body = NewerListInput.model_validate({"context": context, **arguments})
    routes._intent(body, "blacklist_global_list")


def test_the_largest_action_context_fits_its_refusal_and_completed_answer() -> None:
    import json

    from fastapi import HTTPException

    from server.insights.api.models_cell_admin import CellActionContext
    from server.insights.app import cell_admin_routes as routes

    context = CellActionContext(
        version=1,
        expected_cell="c" * 32,  # the longest name `cell_identity.NAME` matches
        # IDENTITY_BYTES of UTF-8 each, which the response keeps unescaped.
        expected_deployment_id="\U0001f600" * (IDENTITY_BYTES // 4),
        expected_bot="\U0001f600" * (IDENTITY_BYTES // 4),
        run_id="a046002d-c888-4b54-852b-167f1cb8a443",
        attempt=2**31 - 1,
        command_digest="0" * 64,
    )
    refusal = routes._refusal(
        context, "blacklist_global_add", HTTPException(422, detail={"code": "invalid_arguments"})
    )
    assert refusal.status_code == 422
    assert json.loads(bytes(refusal.body))["code"] == "invalid_arguments"
    metadata = {
        "version": 1,
        "status": "completed",
        "context": context.model_dump(),
        "action": "blacklist_global_add",
        "started_audit": "0" * 64,
        "completed_audit": "0" * 64,
    }
    assert len(routes._encode(metadata, 2048)) <= 2048


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("expected_bot", "b" * (IDENTITY_BYTES + 1)),
        ("expected_deployment_id", "d" * (IDENTITY_BYTES + 1)),
        ("expected_cell", "Alpha"),
    ],
)
def test_a_context_past_the_cell_bounds_is_refused(field: str, value: str) -> None:
    from pydantic import ValidationError

    from server.insights.api.models_cell_admin import CellActionContext

    with pytest.raises(ValidationError):
        CellActionContext.model_validate({**_context(), field: value})
