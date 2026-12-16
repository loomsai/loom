"""Served marks and check views as a reader is told them, for the note and hit tests:
code marks, and decision marks with each decision as its reader may know of it."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from server.knowledge.domain import marks
from server.knowledge.domain.mark_notes import (
    CheckView,
    ServedDecision,
    ServedMark,
    ServedPart,
    ServedPlace,
)
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.domain.text_owner import TextOwner

AT = datetime(2026, 12, 1, 9, 0)
ANCHORED = "3f9c0a1b2c4d" + "5e6f7a8b9c0d1e2f3a4b5c6d"
LATEST = "a1b2c3d4e5f6" + "a7b8c9d0e1f2a3b4c5d6e7f8"
CHECKED = "0123456789ab" + "cdef0123456789abcdef0123"
REPO = TextOwner(kind="repository", repo="r1", repo_name="widgets", repo_path="docs/specs/auth.md")


def part(**over: Any) -> ServedPart:
    """A changed body of `validateToken`, now `verifyToken` in another file."""
    base = ServedPart(
        key="p1",
        kind="symbol",
        channel="inline",
        declared="#validateToken",
        declared_in="",
        repo_id="r1",
        code_namespace="widgets",
        change_readable=True,
        state="changed",
        change_kind="body",
        open=True,
        anchored_commit=ANCHORED,
        first_commit=LATEST,
        latest_commit=LATEST,
        latest_author="ada",
        place=ServedPlace("src/auth/verify.ts", "verifyToken", 12, 40),
        was=ServedPlace("src/auth/validate.ts", "validateToken", 3, 30),
        opened_at=AT,
        returned_at=None,
        closed=None,
    )
    return replace(base, **over)


def unreadable(p: ServedPart) -> ServedPart:
    """`p` as `marks_read.served` tells a caller who cannot read its repository."""
    return replace(
        p,
        code_namespace="",
        change_readable=False,
        anchored_commit="",
        first_commit="",
        latest_commit="",
        latest_author="",
        place=None,
        was=None,
    )


def mark(*parts: ServedPart, **over: Any) -> ServedMark:
    """An open code mark of the section `Auth` holding `parts` (one changed part when
    none is given)."""
    held = parts or (part(),)
    readable = all(p.change_readable for p in held)
    base = ServedMark(
        mark_id="m1",
        cause="code",
        section_key="s1",
        section="Auth",
        section_path=("Auth",),
        repo_ids=("r1",),
        code_namespaces=("widgets",),
        repo_labels=("widgets",),
        worst_state=held[0].state,
        demotes=True,
        sorts_last=False,
        change_readable=readable,
        first_commit=LATEST if readable else "",
        latest_commit=LATEST if readable else "",
        latest_commit_author="ada" if readable else "",
        section_sha256="h1",
        opened_at=AT,
        changed_at=AT,
        parts=held,
        body_label=False,
    )
    return replace(base, **over)


def check(**over: Any) -> CheckView:
    """`widgets` checked up to CHECKED, level with the index, for a reader."""
    base = CheckView(
        repo_label="widgets",
        state="checked",
        reason="",
        checked_commit=CHECKED,
        lag_s=0,
        error="",
        documents_off=False,
        anchored=True,
        repo_id="r1",
        readable=True,
    )
    return replace(base, **over)


# ---- Decision marks ----

D = "code-shop/decision:3f9a0c2e7b1d4a55"
D2 = "code-shop/decision:77c2d1e09a4b6f18"
SCENARIO = "Retry delay for failed upload parts"
S2_SCENARIO = "Exponential backoff for part retries"
S2_OUTCOME = "Cap part-retry backoff at 20 s and stop after 8 attempts."
DECIDED_ON = datetime(2026, 12, 14, 9, 0)


def superseded(key: str = D, successor: str = D2, **over: Any) -> ServedDecision:
    """`key`, superseded on DECIDED_ON by a readable `successor`, both printed in full (the
    document is in team-arch)."""
    ns, _, bare = key.rpartition("/")
    base = ServedDecision(
        readable=True,
        namespace=ns,
        key=bare,
        printed=key,
        stage="decided",
        change_kind="superseded",
        changed_at=DECIDED_ON,
        scenario=SCENARIO,
        successor=successor,
        successor_printed=successor,
        successor_readable=True,
        successor_scenario=S2_SCENARIO,
        successor_outcome=S2_OUTCOME,
        revision_used=3,
        revision_now=4,
    )
    return replace(base, **over)


def changed(kind: str, **over: Any) -> ServedDecision:
    """D changed by `kind` on DECIDED_ON, named by no successor."""
    return superseded(
        change_kind=kind,
        successor="",
        successor_printed="",
        successor_readable=False,
        successor_scenario="",
        successor_outcome="",
        **over,
    )


def decision_mark(*decisions: ServedDecision, **over: Any) -> ServedMark:
    """An open document-level decision mark, one open part per decision, served as
    `marks_read.served` serves them; it ranks its document lower unless `over` says."""
    parts = tuple(
        part(
            key=f"{d.namespace}/{d.key}" if d.readable else f"hidden:{i:016x}",
            kind="decision",
            channel="frontmatter",
            declared="",
            repo_id="",
            code_namespace="",
            change_readable=d.readable,
            state="deleted" if d.change_kind == "superseded" else "revised",
            change_kind="",
            anchored_commit="",
            first_commit="",
            latest_commit="",
            latest_author="",
            place=None,
            was=None,
            decision=d,
        )
        for i, d in enumerate(decisions)
    )
    fields: dict[str, Any] = {
        "cause": "decision",
        "section_key": "",
        "section": "",
        "section_path": (),
        "repo_ids": (),
        "code_namespaces": (),
        "repo_labels": (),
        "change_readable": all(d.readable for d in decisions),
        "first_commit": "",
        "latest_commit": "",
        "latest_commit_author": "",
    }
    return mark(*parts, **(fields | over))


def decision_change(key: str = D, **over: Any) -> PartChange:
    """`key` superseded by D2 on DECIDED_ON, as the link pass records the change."""
    fields: dict[str, Any] = {
        "key": key,
        "kind": "decision",
        "channel": "frontmatter",
        "declared": "",
        "state": "deleted",
        "change_kind": "superseded",
        "commit": "",
        "author": "",
        "place": None,
        "was": None,
        "revision_used": 3,
        "revision_now": 4,
        "successor": D2,
        "changed_at": "2026-12-14T09:00:00.000+00:00",
    }
    return PartChange(**(fields | over))


def stored_decision_mark(
    *changes: PartChange,
    namespace: str = "team-arch",
    source_uri: str = "specs/upload.md",
    mark_id: str = "m-decision",
) -> Mark:
    """A decision mark as stored, before it is served: one part per change (D superseded
    when none is given)."""
    out = marks.raise_parts(
        None,
        list(changes) or [decision_change()],
        namespace=namespace,
        source_uri=source_uri,
        cause="decision",
        section_key="",
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id=mark_id,
    )
    assert out is not None
    return out
