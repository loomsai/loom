"""decision.record `supersedes` on a live server: the named decision leaves `superseded`
with the new decision as its successor, and the documents resting on it are named in the
answer and, beforehand, by memory.backlinks, only when the caller can read them.

A defect these fail on: a supersede that leaves the named decision live, names no
successor or closes nothing; an answer that lists no resting document, or one in a
namespace the caller cannot read; a backlinks read that lists none for a decision key.

The `rests_on` edge is written in-process, as the link effects write one for a
`decisions:` entry once the fleet gate opens, so the test does not wait on the gate. Skips
without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.knowledge.domain.document_links import target_key  # noqa: E402
from server.knowledge.store import document_links  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

S = "kb/retries.md"
TITLE = "Retry policy"


class _Loom:
    """One org: a namespace of decisions and documents the caller writes, and one it
    cannot read."""

    def __init__(self, url: str, mint: Callable[..., str]) -> None:
        self.url, self.org = url, unique_org("supersedes")
        self.ns = f"sup-{uuid.uuid4().hex[:8]}"
        self.hidden = f"sup-hidden-{uuid.uuid4().hex[:6]}"
        self.token = mint(org=self.org, namespaces=[self.ns], roles=["writer"])
        self.hidden_token = mint(org=self.org, namespaces=[self.hidden], roles=["writer"])

    def post(
        self, op: str, body: dict[str, Any], *, ns: str = "", token: str = ""
    ) -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, "namespace": ns or self.ns, **body},
            headers={"Authorization": f"Bearer {token or self.token}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
        return r.json()

    def record(self, scenario: str, **kw: Any) -> dict[str, Any]:
        return self.post(
            "decision.record",
            {
                "agent": "claude-code",
                "category": "billing",
                "scenario": scenario,
                "reasoning": "A failed charge is retried before the account is suspended.",
                "outcome": "retry three times, an hour apart",
                **kw,
            },
        )

    def document(self, ns: str, token: str) -> None:
        self.post(
            "knowledge.upsert",
            {
                "source_uri": S,
                "title": TITLE,
                "content": "# Retries\n\nA failed charge is retried three times.\n",
            },
            ns=ns,
            token=token,
        )

    def rests_on(self, ns: str, key: str) -> None:
        """The document at `ns`/S rests on the decision `key` of this namespace."""
        edge = document_links.link_row(
            org=self.org,
            namespace=ns,
            source_uri=S,
            kind="rests_on",
            edge_id=str(uuid.uuid4()),
            declared_by="frontmatter",
            target_namespace=self.ns,
            target_uri=key,
            target_key=target_key(self.org, self.ns, key),
            target_user_id="-",
            target_revision=1,
            target_sha256="0" * 64,
        )
        run(lambda: document_links.insert([edge]))


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any) -> _Loom:
    return _Loom(control_plane_url, mint_test_token)


def test_supersedes_marks_d_superseded_with_d2_as_successor(loom: _Loom) -> None:
    from server.memory.app.decision_targets import key_states

    d = loom.record("How often is a failed charge retried?")["memory_key"]
    out = loom.record("How is a failed charge recovered?", supersedes=[d])
    d2 = out["memory_key"]
    assert out["superseded_keys"] == [d] and out["supersedes_skipped"] == []
    state = run(lambda: key_states(loom.org, loom.ns, [d]))[d]
    assert not state.live
    assert state.departure == "superseded" and state.successor_key == d2
    # The same call again finds D's row behind D2's and answers as the first call did.
    again = loom.record("How is a failed charge recovered?", supersedes=[d])
    assert again["superseded_keys"] == [d] and again["supersedes_skipped"] == []


def test_record_d2_returns_s_in_resting_documents(loom: _Loom) -> None:
    d = loom.record("How often is a failed charge retried?")["memory_key"]
    loom.document(loom.ns, loom.token)
    loom.rests_on(loom.ns, d)
    out = loom.record("How is a failed charge recovered?", supersedes=[d])
    assert out["resting_documents"] == [{"namespace": loom.ns, "source_uri": S, "title": TITLE}]
    assert out["resting_documents_total"] == 1
    assert f"1 document rests on {d}" in out["next"] and TITLE in out["next"]


def test_backlinks_list_s_beforehand(loom: _Loom) -> None:
    d = loom.record("How often is a failed charge retried?")["memory_key"]
    loom.document(loom.ns, loom.token)
    loom.rests_on(loom.ns, d)
    out = loom.post("memory.backlinks", {"agent": "claude-code", "memory_key": d})
    assert out["resting_documents"] == [{"namespace": loom.ns, "source_uri": S, "title": TITLE}]
    assert out["resting_documents_total"] == 1


def test_reader_scope_keeps_unreadable_documents_out(loom: _Loom) -> None:
    d = loom.record("How often is a failed charge retried?")["memory_key"]
    loom.document(loom.hidden, loom.hidden_token)
    loom.rests_on(loom.hidden, d)
    before = loom.post("memory.backlinks", {"agent": "claude-code", "memory_key": d})
    assert before["resting_documents"] == [] and before["resting_documents_total"] == 0
    out = loom.record("How is a failed charge recovered?", supersedes=[d])
    assert out["superseded_keys"] == [d]
    assert out["resting_documents"] == [] and out["resting_documents_total"] == 0
    assert "rests on" not in out["next"]
