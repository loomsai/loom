"""mentor.guide serves skills/loom/ as shipped, and every op the guide names exists."""

from __future__ import annotations

import asyncio
import re

import pytest

import server
from server.auth.authz import Role
from server.auth.jwt import AuthInfo
from server.core.paths import AGENT_GUIDE_DIR, REPO_ROOT
from server.insights.api.models_mentor import MentorGuideInput
from server.insights.app.mentor_guide import handle_mentor_guide
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import gates


def _guide(part: str):
    return asyncio.run(handle_mentor_guide(MentorGuideInput(part=part)))


def test_skill_part_is_the_body_without_frontmatter_and_carries_the_version() -> None:
    out = _guide("skill")
    assert out.version == server.__version__
    assert out.text.startswith("# loom")
    assert "description:" not in out.text


def test_all_is_the_skill_followed_by_the_reference() -> None:
    skill, reference, both = _guide("skill").text, _guide("reference").text, _guide("all").text
    assert both == skill + "\n" + reference
    assert reference == (AGENT_GUIDE_DIR / "reference.md").read_text(encoding="utf-8")


# Dotted names in the guide that are not ops: SDK call paths and the guide's own files.
_NOT_OPS = ("agent.", "loom.", "reference.md")


def _named_ops(text: str) -> set[str]:
    # A backticked dotted name, alone or opening a call (`run.begin(goal=...)`).
    names = set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)[`(]", text))
    return {n for n in names if not n.startswith(_NOT_OPS)}


def test_every_op_the_guide_names_is_registered() -> None:
    named = _named_ops(_guide("all").text)
    assert named, "the guide names no op"
    assert named <= set(OPERATIONS_BY_NAME), sorted(named - set(OPERATIONS_BY_NAME))


def test_every_op_the_guide_names_carries_its_experimental_and_not_on_mcp_markers() -> None:
    # A name alone (`memory.set`†) or opening a call (`run.begin(goal=...)`†): the
    # markers follow the span's closing backtick.
    for name, experimental, hidden in re.findall(
        r"`([a-z_]+(?:\.[a-z_]+)+)(?:\([^`]*\))?`(†?)(‡?)", _guide("all").text
    ):
        if name in OPERATIONS_BY_NAME:
            assert bool(experimental) == (OPERATIONS_BY_NAME[name].maturity == "experimental"), name
            assert bool(hidden) == (name in _MCP_HIDDEN_OPS), name


def test_the_guide_reads_a_proposed_receipt() -> None:
    """Fails when "Read every answer" has no row for a `memory.set` the review rule
    stored as a proposal, under the code the server puts in `advisories`: the row above
    it reads an advisory about the value's shape, so without this one an agent has no
    reading of a write that only waits for an admin. Fails too when the row sends the
    agent to another op than the one the server's refusal over an accepted fact names."""
    from server.memory.domain import review_policy

    code = review_policy.SET_ADVISORY.split(":", 1)[0]
    table = re.search(
        r"^## Read every answer\n(.*?)(?=^## )", _guide("skill").text, re.DOTALL | re.MULTILINE
    )
    assert table, 'the guide has no section "Read every answer"'
    rows = [line for line in table.group(1).splitlines() if f"`{code}`" in line]
    assert len(rows) == 1, f"one row reads `{code}`, not {len(rows)}"
    seen, _means, do = (cell.strip() for cell in rows[0].strip("|").split("|"))
    for needed in ('`status: "proposed"`', "`advisories`", "`memory.set`"):
        assert needed in seen, f"the row's first cell lacks {needed}"
    (op,) = _named_ops(do)
    assert f"`{op}`" in review_policy.SET_OVER_FACT, f"the server's refusal does not name {op}"


# Every kind of token that may read the guide, with the roles the server gives it
# (an end user's: server/auth/jwt.py; an end user reaches it over HTTP, not MCP).
_CALLERS = {
    "viewer": AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("n",),
        roles=(Role.VIEWER,),
        is_service_account=True,
    ),
    "narrowed-to-one-user": AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("n",),
        roles=(Role.VIEWER,),
        is_service_account=True,
        read_scope="own_user",
        read_user_id="u1",
    ),
    "own-user-unpinned": AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("n",),
        roles=(Role.VIEWER,),
        is_service_account=True,
        read_scope="own_user",
    ),
    "end-user": AuthInfo(
        subject="user:u1",
        org="acme",
        namespaces=(),
        roles=(Role.VIEWER,),
        is_service_account=False,
        read_scope="own_user",
        read_user_id="u1",
    ),
}


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_every_token_that_may_read_the_guide_is_admitted(caller: str) -> None:
    # The guide holds no memory.
    auth = _CALLERS[caller]
    op = OPERATIONS_BY_NAME["mentor.guide"]
    target = gates.authz_target(op, org="acme", namespace=None, auth=auth)
    asyncio.run(gates.authorize(op, auth, target, transport="http"))
    gates.read_scope(op, auth, MentorGuideInput())


def test_loom_op_returns_the_guide_in_structured_content(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.mcp as mcp
    from server.settings import settings

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    app = FastAPI()
    mcp.attach(app)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": "mentor.guide", "arguments": {}}},
    }
    body = TestClient(app).post("/mcp", json=call).json()["result"]
    assert not body.get("isError"), body
    # Some clients hand the model only structuredContent: the text must be there.
    assert body["structuredContent"]["text"] == _guide("skill").text
    assert body["structuredContent"]["version"] == server.__version__


def test_the_image_ships_the_guide() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    assert "COPY skills/loom ./skills/loom" in dockerfile
