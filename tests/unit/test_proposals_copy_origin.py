"""`memory.proposals` names where a proposal a copy rule's run wrote came from: the source
namespace stored on the row, and the rule and revision of the run. A row without the
rule's marker and its lineage names neither, and a source is named only to a caller who
reads it.

Each test runs the handler over the listing's own statements on the production table."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz
from server.auth.fail_closed import answered_unverified
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.identity.app import restricted_access
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_proposals import MemoryProposalsInput
from server.memory.app import proposals, proposals_ops
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.proposal_history import no_text_history

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_HASH = "ab" * 32


def _row(
    n: int, key: str, *, source: str = "", trace: str = "", version: int = 1, agent: str = "-"
) -> str:
    return (
        f"('o', 'n', '{agent}', '-', '-', '00000000-0000-0000-0000-0000000000{n:02d}', '{key}', "
        f"'lesson', 'text of {key}', 'proposed', 'human:alice', '{_HASH}', '{source}', "
        f"'{trace}', '2026-01-{n:02d} 00:00:00', {version})"
    )


# Not folded on insert: `share/deploys` holds the version an earlier revision of the rule
# proposed beside the one that replaced it, as it does until a merge.
_SETUP = (
    "SET optimize_on_insert = 0",
    ddl("memory"),
    # The namespace holds no regression suite: no proposal lists checks.
    ddl("knowledge_suites"),
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
    "memory_key, memory_type, value, status, actor, content_sha256, "
    "cross_promoted_from_namespace, source_trace, created_at, version) VALUES "
    + ", ".join(
        [
            _row(1, "share/deploys", source="notes", trace="copy_rule:shared@2"),
            _row(1, "share/deploys", source="notes", trace="copy_rule:shared@3", version=2),
            _row(2, "share/pager", source="on-call", trace="copy_rule:on-call_notes@12"),
            # From a restricted source.
            _row(8, "sealed/keys", source="vault", trace="copy_rule:sealed@1"),
            # Text a writer proposed at the key of a run's proposal: the row keeps the copy's
            # lineage under the writer's trace, or under none.
            _row(3, "rewritten", source="notes", trace="conversation:copy_rule:shared@3"),
            _row(4, "rewritten_untraced", source="notes"),
            # No copy: written into the namespace, with and without a trace.
            _row(5, "own", agent="w"),
            _row(6, "own_traced", trace="ticket 12, see copy_rule:shared@3", agent="w"),
            # The rule's marker on a row that names no source is not the rule's.
            _row(7, "no_lineage", trace="copy_rule:shared@3", agent="w"),
        ]
    ),
)


async def _listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, str]]:
    """`(copied_from, copy_rule)` of every proposal the listing answers, by key."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy()

    async def _none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "graded_counts", _none)
    no_text_history(monkeypatch)
    monkeypatch.setattr(proposals_ops, "_usage_counts", _none)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: LocalCH(*_SETUP))
    monkeypatch.setattr(proposals_ops, "request_scope", lambda: WHOLE_NAMESPACE)
    out = await proposals_ops.handle_memory_proposals(MemoryProposalsInput(org="o", namespace="n"))
    return {p.memory_key: (p.copied_from, p.copy_rule) for p in out.proposals}


@pytest.fixture
async def origins(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, str]]:
    return await _listed(monkeypatch)


async def test_a_rule_made_proposal_names_its_source_and_rule(
    origins: dict[str, tuple[str, str]],
) -> None:
    """Fails when either field is blank, when the revision is an earlier version's, or
    when a rule id or a revision is cut."""
    assert origins["share/deploys"] == ("notes", "shared@3")
    assert origins["share/pager"] == ("on-call", "on-call_notes@12")


async def test_text_written_at_a_copys_key_names_neither(
    origins: dict[str, tuple[str, str]],
) -> None:
    """Fails when lineage without the rule's marker names a source, or when a trace that
    only contains the marker names a rule: no run wrote that row's text."""
    assert origins["rewritten"] == ("", "")
    assert origins["rewritten_untraced"] == ("", "")


async def test_a_proposal_that_is_no_copy_names_neither(
    origins: dict[str, tuple[str, str]],
) -> None:
    """Fails when a caller-written trace or a row without lineage fills a field."""
    assert origins["own"] == ("", "")
    assert origins["own_traced"] == ("", "")
    assert origins["no_lineage"] == ("", "")


async def test_a_source_is_named_only_to_its_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reviewer reads neither `vault`, which is restricted, nor `notes`. Fails when
    it is told either source, is not told the rule that read it, which names no
    namespace, or when a reviewer granted `vault` is told it without the note a read of
    it leaves."""
    grants: set[str] = set()
    noted: list[tuple[str, str, str]] = []

    async def row_in_scope(org: str, namespace: str, *_a: Any, **_k: Any) -> bool:
        return namespace in grants

    async def note(auth: Any, *, op: str, org: str, namespace: str, transport: str) -> bool:
        noted.append((op, namespace, transport))
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    request_work.begin().admitted = ("o", "n")
    withheld = await _listed(monkeypatch)
    assert (withheld["sealed/keys"], withheld["share/deploys"]) == (
        ("", "sealed@1"),
        ("", "shared@3"),
    )
    assert noted == []
    grants.add("vault")
    named = await _listed(monkeypatch)
    assert named["sealed/keys"] == ("vault", "sealed@1")
    assert named["share/deploys"] == ("", "shared@3")
    assert noted == [("memory.proposals", "vault", "copy_origin")]


async def test_a_check_that_fails_withholds_the_name_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a scope check that raises fails the listing, names its source, leaves
    the request unmarked, or withholds a source whose check was made."""

    async def row_in_scope(org: str, namespace: str, *_a: Any, **_k: Any) -> bool:
        if namespace == "vault":
            raise BackendUnavailableError("the grants could not be read")
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    request_work.begin()
    with caplog.at_level("WARNING", logger=restricted_access.__name__):
        origins = await _listed(monkeypatch)
    assert origins["sealed/keys"] == ("", "sealed@1")
    assert origins["share/deploys"] == ("notes", "shared@3")
    assert answered_unverified()
    logged = [r.getMessage() for r in caplog.records if r.name == restricted_access.__name__]
    # The error's class, never its text.
    assert logged == [
        "memory.proposals: the caller's reach of a namespace the answer names could not be "
        "checked (BackendUnavailableError); the name is withheld"
    ]
