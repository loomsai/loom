"""The capability words a reader's spec may claim and the `conformance` block that claims
them. The words are the server's (`server.knowledge.domain.source_contract.WORDS`), in the
same order; an integration test holds the two equal, since the worker imports no server
code."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Word = Literal[
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
    "identities",
    "service_auth",
    "live_ops",
    "relations",
    "facets",
]
WORDS: Final[tuple[Word, ...]] = get_args(Word)

_Scope = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Conformance(BaseModel):
    """What a spec claims and the evidence it is judged on: the recorded fixtures in an
    absolute directory, pinned by `fixtures_sha256` (`fixtures.fixtures_digest`), and the
    scopes its credential was granted. The block sits inside the spec, so its digest, and
    with it every fixture byte, moves the spec's digest."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    words: tuple[Word, ...] = Field(..., min_length=1, max_length=len(WORDS))
    fixtures: str | None = Field(None, max_length=1024)
    fixtures_sha256: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    scopes: tuple[_Scope, ...] = Field((), max_length=32)

    @model_validator(mode="after")
    def _coherent(self) -> Conformance:
        if len(set(self.words)) != len(self.words):
            raise ValueError("a word is claimed once")
        if (self.fixtures is None) != (self.fixtures_sha256 is None):
            raise ValueError("fixtures and fixtures_sha256 come together")
        if self.fixtures is not None and not PurePosixPath(self.fixtures).is_absolute():
            raise ValueError("fixtures is an absolute directory")
        return self
