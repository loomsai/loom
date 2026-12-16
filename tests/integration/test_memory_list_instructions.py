"""memory.list's instruction-file filters against a running server: a pasted marker finds its
memory in the listed namespace, the `declined` state leaves out an undone decline, and the
refs ride entries the dashboard projects without naming them.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from tests.integration._resources import unique_org
from tests.integration.test_instructions import AGENT, _marker, _ok, _post, _Repo

# The fields the dashboard's Memories page names (frontend MEMORIES_LIST_FIELDS, in part).
PAGE_FIELDS = ["memory_key", "value", "tags"]


def _list(repo: _Repo, namespace: str, **filters: Any) -> list[dict[str, Any]]:
    body = {"org": repo.org, "namespace": namespace, "agent": AGENT} | filters
    return list(_ok(repo.base, repo.admin, "memory.list", body)["entries"])


def _keys(entries: list[dict[str, Any]]) -> list[str]:
    return [e["memory_key"] for e in entries]


def test_marker_filter(control_plane_url: str, mint_test_token: Any) -> None:
    org, tag = unique_org("list-marker"), uuid.uuid4().hex[:6]
    ns, other = f"app-{tag}", f"other-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    mine = _marker(repo.remember(ns, "conventions/format"))
    repo.remember(ns, "conventions/lint")
    elsewhere = _marker(repo.remember(other, "conventions/format"))

    # Under the Postgres memory authority the list reads ClickHouse's copy, which can lag
    # a write by seconds.
    for _ in range(30):
        if found := _keys(_list(repo, ns, marker=mine)):
            break
        time.sleep(1)
    assert found == ["conventions/format"]
    assert _list(repo, ns, marker=elsewhere) == []
    assert _list(repo, ns, marker="loom:0123456789ab.01234567") == []
    body = {"org": org, "namespace": ns, "agent": AGENT, "marker": "loom:0123"}
    assert _post(control_plane_url, repo.admin, "memory.list", body).status_code == 422


def test_instruction_state_skips_undone_declines(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("list-declined"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    written = repo.remember(ns, "conventions/format")
    marker = _marker(written)
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [marker])
    assert _keys(_list(repo, ns, instruction_state="present")) == ["conventions/format"]

    # The line gone from a later commit: the ref is declined.
    assert repo.sync(writer, [ns], [])["declined"] == 1
    assert _keys(_list(repo, ns, instruction_state="declined")) == ["conventions/format"]
    assert _list(repo, ns, instruction_state="present") == []

    undo = {"org": org, "repo": repo.tag, "namespaces": [ns], "undeclined": [marker[5:17]]}
    assert _ok(control_plane_url, writer, "memory.instructions_sync", undo)["undeclined"] == 1
    assert _list(repo, ns, instruction_state="declined") == []


def test_refs_ride_projected_entries(control_plane_url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("list-refs"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    carried = repo.remember(ns, "conventions/format")
    repo.remember(ns, "conventions/lint")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [_marker(carried)])

    by_key = {e["memory_key"]: e for e in _list(repo, ns, fields=PAGE_FIELDS)}
    [ref] = by_key["conventions/format"]["instruction_refs"]
    assert (ref["repo"], ref["path"], ref["state"], ref["current"]) == (
        repo.tag,
        "AGENTS.md",
        "present",
        True,
    )
    assert "instruction_refs" not in by_key["conventions/lint"]
