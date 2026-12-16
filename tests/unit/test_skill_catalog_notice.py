"""A built-in skill's notice names the route this server serves it through.

The guide is served by `mentor.guide`; the other two by the MCP skills extension, which
`mcp_skills_enabled` turns off. These tests fail when the notice names a route the
server does not serve, when it does not follow the setting, or when it is declared
after the text it introduces.
"""

from __future__ import annotations

import asyncio

import pytest

import server
from server.identity.api.models_skills import SkillGetInput, SkillGetOutput
from server.identity.app import skills
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp_skills

SERVED = ("loom-code", "loom-memory")


def _notice(name: str) -> str:
    asked = SkillGetInput(org="o", namespace="n", name=name, kind="builtin")
    return asyncio.run(skills.handle_skill_get(asked)).notice


def _transport_serves() -> set[str]:
    """The skills the MCP transport serves a connection that lists both tools."""
    return {e["frontmatter"]["name"] for e in mcp_skills.served("coding", None)}


@pytest.mark.parametrize("enabled", [True, False])
def test_the_guides_notice_names_mentor_guide_whatever_the_setting(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", enabled)
    notice = _notice("loom")
    assert "served through `mentor.guide`" in notice and "mentor.guide" in OPERATIONS_BY_NAME
    assert f"version {server.__version__}" in notice
    assert "skills extension" not in notice and "not served" not in notice


def test_a_served_skills_notice_names_the_mcp_skills_extension_while_it_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    assert _transport_serves() == set(SERVED)
    for name in SERVED:
        notice = _notice(name)
        assert "served through the MCP skills extension" in notice
        assert f"version {server.__version__}" in notice
        assert "mentor.guide" not in notice and "not served" not in notice


def test_with_the_setting_off_the_notice_names_no_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", False)
    assert _transport_serves() == set()
    for name in SERVED:
        notice = _notice(name)
        assert "not served: `mcp_skills_enabled` is off" in notice
        assert "skills extension" not in notice and "mentor.guide" not in notice
        assert f"version {server.__version__}" in notice


def test_the_notice_follows_the_setting_between_two_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    on = _notice("loom-memory")
    monkeypatch.setattr(settings, "mcp_skills_enabled", False)
    off = _notice("loom-memory")
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    assert on != off and _notice("loom-memory") == on


@pytest.mark.parametrize("name", ["loom", *SERVED])
def test_the_notice_says_what_the_server_serves_not_what_a_client_loaded(name: str) -> None:
    notice = _notice(name)
    assert notice.startswith("Built into this Loom server")
    assert notice.endswith("This is what the server serves, not what a client has loaded.")


def test_notice_is_declared_before_the_text_fields() -> None:
    fields = list(SkillGetOutput.model_fields)
    assert fields.index("notice") < fields.index("content") < fields.index("files")
    # The wire keeps the declared order.
    answer = asyncio.run(
        skills.handle_skill_get(SkillGetInput(org="o", namespace="n", name="loom", kind="builtin"))
    )
    assert list(answer.model_dump()) == fields
