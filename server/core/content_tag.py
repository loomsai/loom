"""The marker of a model field that holds content.

Content is text or row values that a document, memory, record, code file or upstream
wrote, so a reader's permission governs who may see it. A field declares it as
`Annotated[str, CONTENT]`; a list, mapping or optional field wraps its whole type
(`Annotated[list[str], CONTENT]`). The classification and its rules live in
`server.operations.content`, which re-exports the marker; it lives here so a model in a
core or domain module, which may not import `server.operations`, can carry it too.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class ContentTag:
    """A plain `Annotated` metadata object: pydantic keeps it in `FieldInfo.metadata` and
    otherwise ignores it, so validation, the JSON schema, the OpenAPI document and every
    generated SDK stay as they are."""


CONTENT: Final = ContentTag()
