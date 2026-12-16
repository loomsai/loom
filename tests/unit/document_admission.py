"""The admission a unit test hands the document store for rows it writes itself."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.knowledge.domain.document_gate import DocumentAdmission


def admitting(*rows: Mapping[str, Any]) -> DocumentAdmission:
    """An admission that names the text of each of `rows`, all of one namespace: what a
    read of the required suites answers when none holds them."""
    first = rows[0]
    return DocumentAdmission(
        str(first["org"]),
        str(first["namespace"]),
        frozenset((str(r["source_uri"]), str(r["content_sha256"])) for r in rows),
    )
