"""Fakes for the out-of-date reads (`server.memory.app.event_ref_reads`).

`marked_head` builds a memory head with exactly the keys `heads_by_identity` returns
(`server.memory.store.code_links._HEADS`), which `marked_memories` publishes to its
callers: `test_event_ref_reads.py::test_marked_head_keys` holds the two to each other, so
a stubbed head cannot carry a key the real statement lacks. `repo_entry` is a configured
repository of org `o`, `marked` an out-of-date memory as `marked_memories` gives it, and
`pr_12_merged` the world in which the real `guidance_event_flags` marks a served row."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RepoConfig
from server.memory.app.event_ref_reads import Marked
from server.memory.domain.event_refs import EventFlag

# The keys of a `heads_by_identity` row, in its SELECT order. The memory id is `mid`.
MARKED_HEAD_KEYS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "actor",
    "mid",
    "value",
    "tags",
    "files",
    "sha",
    "status",
    "tombstoned_at",
    "pinned",
    "lock_mode",
    "lock_until",
    "verified_by",
    "verified_sha256",
    "verified_at",
    "sensitivity",
    "updated_at",
    "memory_type",
    "valid_to",
    "invalid_at",
    "temporal_anchor",
)


def marked_head(
    text: str = "Auth refactor in progress, waiting on PR #12.", **fields: Any
) -> dict[str, Any]:
    """A served memory head holding `text`, with `fields` over it; a field the real
    statement does not return is refused."""
    if unknown := fields.keys() - set(MARKED_HEAD_KEYS):
        raise TypeError(f"heads_by_identity returns no {', '.join(sorted(unknown))}")
    head: dict[str, Any] = {
        "org": "o",
        "namespace": "personal",
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "project/status/auth",
        "actor": "human:ana",
        "mid": "00000000-0000-0000-0000-000000000001",
        "value": json.dumps(text),
        "tags": [],
        "files": [],
        "sha": hashlib.sha256(text.encode()).hexdigest(),
        "status": "active",
        "tombstoned_at": None,
        "pinned": False,
        "lock_mode": "",
        "lock_until": None,
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "sensitivity": "",
        "updated_at": datetime(2026, 12, 1, 9, 0),
        "memory_type": "semantic",
        "valid_to": None,
        "invalid_at": None,
        "temporal_anchor": None,
    }
    return head | fields


def repo_entry(remote: str, namespace: str, repo: str, **fields: Any) -> RepoConfig:
    """A repository of org `o` configured in the registry, indexed into `namespace`."""
    return RepoConfig(
        org="o",
        namespace=namespace,
        repo=repo,
        git_dir=f"/tmp/{namespace}.git",
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="token",
        source="registry",
        **fields,
    )


def marked(n: int) -> Marked:
    """Out-of-date memory `n`: PR #n merged after it was written."""
    head = marked_head(
        f"Auth refactor in progress in PR #{n}.",
        memory_key=f"project/status/{n}",
        mid=f"00000000-0000-0000-0000-{n:012d}",
    )
    flag = EventFlag(
        ref=f"#{n}",
        kind="pr",
        state="merged",
        at=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        title="Auth refactor",
        cue="in_progress",
    )
    return Marked({}, head, flag)


WIDGETS = "https://github.com/acme/widgets.git"
WIDGETS_TAG = repo_tag(WIDGETS)
MERGED_AT = datetime(2026, 12, 9, 10, 0)


def pr_12_merged(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], *, cns: str = "code-widgets"
) -> None:
    """The world in which the real `guidance_event_flags` reads `rows` (served rows
    tagged `WIDGETS_TAG`, with `namespace`, `memory_id`, `content_sha256`, `files` and
    `user_id`): `acme/widgets` indexed into `cns`, an `in_progress` ref on PR #12 from each
    row's current text written on 1 December, and the PR merged at `MERGED_AT`. The
    caller may read every namespace."""
    from server.auth import authz
    from server.code.app import memory_links
    from server.core.hashing import hash_text
    from server.memory.app.code_link_reads import inputs_hash
    from server.memory.store import event_refs
    from server.settings import settings

    refs = [
        {
            "namespace": r["namespace"],
            "memory_id": r["memory_id"],
            "code_namespace": cns,
            "ref": "12",
            "cue": "in_progress",
            "inputs_hash": inputs_hash(
                hash_text(r["content_sha256"]), list(r["files"]), cns, r["user_id"]
            ),
            "written_at": datetime(2026, 12, 1, 9, 0),
        }
        for r in rows
    ]
    merged = {
        "src": "gh",
        "is_pr": True,
        "state": "closed",
        "state_reason": "",
        "title": "Auth refactor",
        "opened_at": datetime(2026, 11, 20, 9, 0),
        "closed_at": MERGED_AT,
        "merged_at": MERGED_AT,
    }

    async def cued(_org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [dict(r) for r in refs if (r["namespace"], r["memory_id"]) in keys]

    async def items(_org: str, _ns: str, numbers: list[int]) -> dict[int, list[dict]]:
        return {12: [merged]} if 12 in numbers else {}

    async def readable(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces", "_registry_loaded"):
        monkeypatch.setattr(repos, name, getattr(repos, name))  # restored after the test
    repos.set_registry_repos([repo_entry(WIDGETS, cns, "acme/widgets")], frozenset())
    monkeypatch.setattr(event_refs, "cued_for_memories", cued)
    monkeypatch.setattr(memory_links, "item_states", items)
    monkeypatch.setattr(authz, "row_reach", readable)
