"""Baselines of document anchors (`anchor_baselines`): prints a write could not take are
hashed at the commit the anchor was taken at, never at a later one.

A defect these fail on: a baseline taken at the pass's head (a change between the write
and the pass is lost), a commit a history rewrite took that fails the pass instead of
being baselined at the head and said, a file that does not parse marked baselined or
left out of the log, and rows hashed under older rules whose state the new prints
contradict left as they were."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from server.code.app import memory_links as code
from server.code.domain.anchor import Definition
from server.knowledge.app import anchor_baselines
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.app.anchor_subject import DocumentAnchors
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row

ORG, CNS = "acme", "acme-billing"
WROTE, HEAD = "w" * 40, "h" * 40


class _Files:
    def __init__(self) -> None:
        self.commits = {WROTE, HEAD}
        self.files: dict[tuple[str, str], code.FileAt | Exception] = {}

    async def has(self, commit: str) -> bool:
        return commit in self.commits

    async def at(self, commit: str, path: str) -> code.FileAt | None:
        found = self.files.get((commit, path))
        if isinstance(found, Exception):
            raise found
        return found

    async def defs(self, commit: str, path: str, name: str) -> list[Definition]:
        f = await self.at(commit, path)
        return [d for d in f.defs if d.qualified_name == name] if f else []


def _charge(body: str, sig: str = "sig-0") -> Definition:
    return Definition(
        "src/billing.py",
        "charge",
        "charge",
        start_line=3,
        end_line=9,
        body_hash=body,
        sig_hash=sig,
        doc_blind_hash=f"blind-{body}",
    )


def _owed(**fields: Any) -> AnchorRow:
    base: dict[str, Any] = {
        "org": ORG,
        "code_namespace": CNS,
        "namespace": "docs",
        "source_uri": "doc://a.md",
        "anchor_key": "k1",
        "kind": "symbol",
        "path": "src/billing.py",
        "qualified_name": "charge",
        "anchored_path": "src/billing.py",
        "anchored_name": "charge",
        "anchored_commit": WROTE,
        "checked_commit": WROTE,
        "fingerprint_version": "",
    }
    return anchor_row(version=100, **(base | fields))


@pytest.fixture
def subject() -> DocumentAnchors:
    return DocumentAnchors(ORG, CNS, _Files(), AnchorPassResult(), head=HEAD, repo_id="r")  # type: ignore[arg-type]


def _files(subject: DocumentAnchors) -> _Files:
    return subject.files  # type: ignore[return-value]


async def test_a_baseline_is_taken_at_the_anchored_commit(subject: DocumentAnchors) -> None:
    _files(subject).files[(WROTE, "src/billing.py")] = code.FileAt([], [_charge("at-write")])
    _files(subject).files[(HEAD, "src/billing.py")] = code.FileAt([], [_charge("at-head")])
    edit = await anchor_baselines._baseline(subject, _owed(), HEAD, "v2")
    assert edit is not None
    (row,) = edit.writes
    assert (row["body_hash"], row["checked_commit"], row["fingerprint_version"]) == (
        "at-write",
        WROTE,
        "v2",
    )
    assert edit.change is None  # still fresh: the follow's catch-up compares it with head
    assert subject.result.errors == [] and subject.result.baselined_at_head == 0


async def test_a_commit_a_rewrite_took_is_baselined_at_head_and_said(
    subject: DocumentAnchors,
) -> None:
    _files(subject).commits = {HEAD}
    _files(subject).files[(HEAD, "src/billing.py")] = code.FileAt([], [_charge("at-head")])
    edit = await anchor_baselines._baseline(subject, _owed(), HEAD, "v2")
    assert edit is not None and edit.writes[0]["body_hash"] == "at-head"
    (error,) = subject.result.errors
    assert "is not in the mirror; taken at the pass head" in error
    assert subject.result.baselined_at_head == 1  # the repository's pass detail counts it


async def test_a_definition_not_found_at_the_anchored_commit_is_unresolved(
    subject: DocumentAnchors, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def candidates(org: str, cns: str, *, names: list[str]) -> list[Definition]:
        return []

    monkeypatch.setattr(code, "candidates", candidates)
    _files(subject).files[(WROTE, "src/billing.py")] = code.FileAt([], [])
    edit = await anchor_baselines._baseline(subject, _owed(), HEAD, "v2")
    assert edit is not None
    (row,) = edit.writes
    assert (row["state"], row["changed_since"]) == ("unresolved", WROTE)
    assert edit.change is not None and edit.change.state == "unresolved"


async def test_a_file_that_does_not_parse_stays_owed(
    subject: DocumentAnchors, caplog: pytest.LogCaptureFixture
) -> None:
    """The pass's errors count the row; the log names the file and carries the parser's text."""
    _files(subject).files[(WROTE, "src/billing.py")] = code.ParseFailed("src/billing.py", "bad")
    with caplog.at_level(logging.WARNING, logger=anchor_baselines.log.name):
        assert await anchor_baselines._baseline(subject, _owed(), HEAD, "v2") is None
    assert subject.result.errors == [f"baseline {ORG}/{CNS}: did not parse"]
    assert [r.getMessage() for r in caplog.records if r.name == anchor_baselines.log.name] == [
        f"document anchors: baseline {ORG}/{CNS} did not parse: src/billing.py: bad"
    ]


async def test_rows_under_old_rules_are_rehashed_and_their_state_turns(
    subject: DocumentAnchors,
) -> None:
    """A fresh row whose new prints at its checked commit differ from its baseline's reads
    changed; a changed row whose new prints agree reads fresh."""
    _files(subject).files[(WROTE, "src/billing.py")] = code.FileAt([], [_charge("base")])
    _files(subject).files[(HEAD, "src/billing.py")] = code.FileAt([], [_charge("now", "sig-1")])
    old = {"fingerprint_version": "v1", "checked_commit": HEAD}
    turned = await anchor_baselines._baseline(subject, _owed(**old, state="fresh"), HEAD, "v2")
    assert turned is not None
    (row,) = turned.writes
    assert (row["state"], row["body_hash"], row["checked_hash"]) == ("changed", "base", "now")
    assert row["change_kind"] == "signature"
    _files(subject).files[(HEAD, "src/billing.py")] = code.FileAt([], [_charge("base")])
    back = await anchor_baselines._baseline(subject, _owed(**old, state="changed"), HEAD, "v2")
    assert back is not None and back.writes[0]["state"] == "fresh"
