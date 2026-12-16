"""What a claimed turn binds a reader to, and the backend that supplies the reader."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .sync_types import SourceReader


@dataclass(frozen=True)
class SyncBinding:
    """The source a claim answered, as its assignment registered it. `ref` and
    `generation` name the host's connection; `items` are the selected documents, or the
    one container of a `listed` source."""

    org: str
    namespace: str
    name: str
    source_id: str
    reader: str
    profile_digest: str
    ref: str
    generation: int
    selection: str
    changed_since: bool
    items: tuple[str, ...]


class SyncBackend(Protocol):
    """The side that holds the connection. `bind` answers the reader of one source, or
    raises `ReaderError` with the code the turn ends on before anything is read;
    `still_bound` says whether that binding still holds."""

    async def bind(self, binding: SyncBinding) -> SourceReader: ...

    async def still_bound(self, binding: SyncBinding) -> bool: ...
