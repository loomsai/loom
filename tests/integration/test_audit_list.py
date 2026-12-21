"""audit.list — tenant-scoped audit_log query with keyset pagination.

Audited operations: memory.delete, memory.promote, memory.demote,
erasure.request, erasure.completed, erasure.exported. We exercise a few
of those to populate the log, then assert audit.list surfaces them
correctly and paginates.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("audit-list")


# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)


@pytest.fixture
def admin_tok(mint_test_token):
    """audit.list needs the viewer role and scopes itself; the tests read with an org
    admin's token that claims every namespace."""
    return mint_test_token(org=ORG, namespaces=["*"], roles=["admin", "writer"])


async def _wait_for_audit(ch_client, ns: str, expected_min: int, timeout_s: float = 5.0) -> int:
    """audit rows are written synchronously inside the handler, but the
    request's audit row insert is sequential — wait briefly for completeness."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    last = 0
    while asyncio.get_event_loop().time() < deadline:
        rows = ch_client.query(
            """
            SELECT count() FROM loom.audit_log
            WHERE org = {org:String} AND namespace = {ns:String}
            """,
            parameters={"org": ORG, "ns": ns},
        ).result_rows
        last = int(rows[0][0])
        if last >= expected_min:
            return last
        await asyncio.sleep(0.1)
    return last


async def _emit_audited_ops(base_url: str, ns: str, n: int) -> None:
    """memory.delete is audited; fire N deletes to seed audit_log."""
    from loom import Agent

    async with Agent(org=ORG, namespace=ns, agent="w", base_url=base_url) as a:
        for i in range(n):
            await a.memory.set(f"k{i}", {"v": i}, memory_type="semantic")
            await a.memory.delete(f"k{i}")


@pytest.mark.asyncio
async def test_empty_namespace_returns_no_rows(control_plane_url: str, admin_tok) -> None:
    from loom import Agent

    ns = f"audlist-empty-{uuid.uuid4().hex[:6]}"
    async with Agent(
        org=ORG,
        namespace=ns,
        agent="reader",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        result = await a.audit.list(limit=10)
    assert result["rows"] == []
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_list_surfaces_audited_ops(control_plane_url: str, ch_client, admin_tok) -> None:
    from loom import Agent

    ns = f"audlist-{uuid.uuid4().hex[:6]}"
    await _emit_audited_ops(control_plane_url, ns, n=3)
    await _wait_for_audit(ch_client, ns, expected_min=3)

    async with Agent(
        org=ORG,
        namespace=ns,
        agent="reader",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        result = await a.audit.list(limit=100)

    assert len(result["rows"]) >= 3
    event_types = {r["event_type"] for r in result["rows"]}
    assert "memory.delete" in event_types
    # Cross-tenancy guard
    for row in result["rows"]:
        assert row["org"] == ORG
        assert row["namespace"] == ns


@pytest.mark.asyncio
async def test_event_type_filter(control_plane_url: str, ch_client, admin_tok) -> None:
    from loom import Agent

    ns = f"audlist-flt-{uuid.uuid4().hex[:6]}"
    await _emit_audited_ops(control_plane_url, ns, n=3)
    await _wait_for_audit(ch_client, ns, expected_min=3)

    async with Agent(
        org=ORG,
        namespace=ns,
        agent="reader",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        result = await a.audit.list(event_type="memory.delete", limit=100)
    assert result["rows"]
    assert all(r["event_type"] == "memory.delete" for r in result["rows"])


@pytest.mark.asyncio
async def test_cursor_pagination_walks_all_rows(
    control_plane_url: str, ch_client, admin_tok
) -> None:
    """Issue many audited ops; walk through with a small page size and
    verify we see every row exactly once."""
    from loom import Agent

    ns = f"audlist-pg-{uuid.uuid4().hex[:6]}"
    await _emit_audited_ops(control_plane_url, ns, n=7)
    await _wait_for_audit(ch_client, ns, expected_min=7)

    seen: list[str] = []
    cursor = None
    async with Agent(
        org=ORG,
        namespace=ns,
        agent="reader",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        # Page size 3; expect to see all 7 deleted-events plus the
        # accompanying delete rows.
        for _ in range(10):  # safety bound
            page = await a.audit.list(limit=3, cursor=cursor, event_type="memory.delete")
            for r in page["rows"]:
                seen.append(r["request_id"])
            cursor = page.get("next_cursor")
            if not cursor:
                break

    # No duplicates across pages
    assert len(seen) == len(set(seen)), f"duplicate request_ids across pages: {seen}"
    assert len(seen) >= 7, f"expected ≥7 deleted events; saw {len(seen)}"


@pytest.mark.asyncio
async def test_cross_namespace_isolation(control_plane_url: str, ch_client, admin_tok) -> None:
    """Two namespaces emit deletes; each only sees its own rows."""
    from loom import Agent

    ns_a = f"audlist-a-{uuid.uuid4().hex[:6]}"
    ns_b = f"audlist-b-{uuid.uuid4().hex[:6]}"

    await _emit_audited_ops(control_plane_url, ns_a, n=2)
    await _emit_audited_ops(control_plane_url, ns_b, n=2)
    await _wait_for_audit(ch_client, ns_a, expected_min=2)
    await _wait_for_audit(ch_client, ns_b, expected_min=2)

    async with Agent(
        org=ORG,
        namespace=ns_a,
        agent="r",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        page_a = await a.audit.list(limit=100)
    async with Agent(
        org=ORG,
        namespace=ns_b,
        agent="r",
        base_url=control_plane_url,
        api_key=admin_tok,
    ) as a:
        page_b = await a.audit.list(limit=100)

    assert all(r["namespace"] == ns_a for r in page_a["rows"])
    assert all(r["namespace"] == ns_b for r in page_b["rows"])
    assert page_a["rows"] and page_b["rows"]


@pytest.mark.asyncio
async def test_rows_include_row_hash(control_plane_url: str, ch_client, admin_tok) -> None:
    """row_hash comes back as a string, not bytes."""
    from loom import Agent

    ns = f"audlist-h-{uuid.uuid4().hex[:6]}"
    await _emit_audited_ops(control_plane_url, ns, n=1)
    await _wait_for_audit(ch_client, ns, expected_min=1)

    async with Agent(
        org=ORG, namespace=ns, agent="r", base_url=control_plane_url, api_key=admin_tok
    ) as a:
        page = await a.audit.list(limit=10)
    row = page["rows"][0]
    assert isinstance(row["row_hash"], str)
    assert len(row["row_hash"]) == 64  # sha-256 hex


@pytest.mark.asyncio
async def test_actor_filter_keeps_only_the_named_actors(
    control_plane_url: str, ch_client, admin_tok, mint_test_token
) -> None:
    """Two service accounts write in one namespace. A page that names one of them, in
    both spellings, holds its rows alone, on every page of the read; a name no row
    holds gives an empty page; and the filter widens nothing: with it, a caller reads
    no row of a namespace its token does not reach."""
    from loom import Agent

    ns = f"audlist-act-{uuid.uuid4().hex[:6]}"
    subjects = {name: f"sa:audlist-{name}-{uuid.uuid4().hex[:6]}" for name in ("one", "two")}
    for name, subject in subjects.items():
        tok = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject=subject)
        async with Agent(
            org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
        ) as a:
            for i in range(3):
                # A value of its own: a deleted value is refused to a later writer.
                await a.memory.set(f"{name}-{i}", {"v": f"{name} {i}"}, memory_type="semantic")
                await a.memory.delete(f"{name}-{i}")
    await _wait_for_audit(ch_client, ns, expected_min=12)

    one = [subjects["one"], f"process:{subjects['one']}"]
    seen: list[dict] = []
    cursor = None
    async with Agent(
        org=ORG, namespace=ns, agent="reader", base_url=control_plane_url, api_key=admin_tok
    ) as a:
        everyone = await a.audit.list(limit=100)
        for _ in range(10):  # safety bound
            page = await a.audit.list(limit=2, cursor=cursor, actor=one)
            seen += page["rows"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
        nobody = await a.audit.list(limit=100, actor=["sa:audlist-nobody"])
    assert {r["actor"] for r in everyone["rows"]} >= {f"process:{s}" for s in subjects.values()}
    mine = [r for r in everyone["rows"] if r["actor"] in one]
    assert len(mine) >= 6 and {r["actor"] for r in mine} == set(one)
    # Every row of the named actor, once, and no row of the other.
    key = lambda r: (r["ts"], r["request_id"], r["row_hash"])  # noqa: E731
    assert sorted(map(key, seen)) == sorted(map(key, mine))
    assert nobody == {"rows": [], "next_cursor": None, "document_sha256s": None}

    # A token that reaches another namespace only: the filter names an actor of `ns`,
    # and the page is empty, as it is for the namespace alone.
    other = f"audlist-oth-{uuid.uuid4().hex[:6]}"
    outsider = mint_test_token(org=ORG, namespaces=[other], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="reader", base_url=control_plane_url, api_key=outsider
    ) as a:
        refused = await a.audit.list(limit=100, actor=one)
    async with Agent(
        org=ORG, namespace=other, agent="reader", base_url=control_plane_url, api_key=outsider
    ) as a:
        elsewhere = await a.transport.post(
            "/v1/audit.list", {"org": ORG, "limit": 100, "actor": one}
        )
    assert refused["rows"] == [] and elsewhere["rows"] == []
