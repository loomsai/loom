"""The covering world of the file hook's tests: `src/auth/token.ts` covered by the
repository's own `docs/specs/auth.md` (a symbol anchor, marked possibly stale) and by a
glob of Loom's `specs/billing.md`, each with its parse record and text."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.code.app.memory_links import IndexedFile
from server.code.domain.anchor import Definition
from server.code.domain.index.repo_documents import KIND_TAG
from server.knowledge.domain.mark_notes import ServedMark
from tests.unit._covering_world import (
    RID,
    SESSION,
    TRUNK,
    World,
    anchor_row,
    indexed,
    install,
    page_document,
)
from tests.unit._served_marks import check, mark

PATH = "src/auth/token.ts"
AUTH = f"repo-doc:{RID}:docs/specs/auth.md"
BILLING = "specs/billing.md"
AUTH_TEXT = "## Token validation\n\nTokens are checked by validateToken before any call.\n"
BILLING_TEXT = (
    "## Rounding\n\nAmounts are rounded half to even, to the cent, before tax is added.\n"
)
AUTH_LINE = "  - docs/specs/auth.md › Token validation (describes validateToken)"
BILLING_LINE = "  - [specs/billing.md] Billing spec › Rounding (covers src/**)"
NOTE = (
    "    (code_state=changed) (the code this section describes changed: `validateToken` "
    "(body), now `verifyToken` at src/auth/verify.ts:12-40, anchored at 3f9c0a1b2c4d, changed "
    "in a1b2c3d4e5f6; check the code before relying on it; fix docs/specs/auth.md in "
    "code-widgets and commit)"
)


def stale(**over: Any) -> ServedMark:
    return mark(
        section_key="tv", section="Token validation", section_path=("Token validation",), **over
    )


def hook_world(monkeypatch: pytest.MonkeyPatch, *, marked: bool = True, **over: Any) -> World:
    """`src/auth/token.ts` covered by the repository's own `docs/specs/auth.md` (a symbol
    anchor, marked when `marked`) and by a glob of Loom's `specs/billing.md`."""
    auth_index, auth_hash = indexed(AUTH_TEXT, {("Token validation",): "tv"})
    billing_index, billing_hash = indexed(BILLING_TEXT, {("Rounding",): "rd"})
    world = World(
        anchors=[
            anchor_row(
                AUTH,
                namespace=TRUNK,
                section_key="tv",
                section_path=["Token validation"],
                section_sha256=auth_hash["tv"],
                declared="#validateToken",
                path=PATH,
                qualified_name="validateToken",
            ),
            anchor_row(
                BILLING,
                section_key="rd",
                section_path=["Rounding"],
                section_sha256=billing_hash["rd"],
                anchor_key="a2",
                kind="glob",
                declared="src/**",
                path="src/",
                qualified_name="",
                glob_class="prefix",
                glob_rank=4,
                tracks=0,
            ),
        ],
        documents=[
            page_document(AUTH, namespace=TRUNK, tags=[KIND_TAG], actor="worker:repo-documents"),
            page_document(BILLING, title="Billing spec"),
        ],
        indexes={(TRUNK, AUTH): auth_index, (SESSION, BILLING): billing_index},
        texts={(TRUNK, AUTH): AUTH_TEXT, (SESSION, BILLING): BILLING_TEXT},
        marks={(TRUNK, AUTH): (stale(),)} if marked else {},
        checks={"r1": check()},
        definitions=[Definition(PATH, "validateToken", "validateToken", start_line=3, end_line=30)],
        files={PATH: IndexedFile("b" * 40, "f" * 40)},
    )
    return install(monkeypatch, replace(world, **over))
