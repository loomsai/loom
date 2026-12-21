"""The attribution opt-out fields `namespace.register` and `collection.settings_set` share:
the change, its dry run and confirmation, its preview and the list's read-back."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field

from server.knowledge.domain.attribution_optout import EMAIL_MAX_CHARS, MAX_CHANGES

OptOutAddField = Annotated[
    list[Annotated[str, Field(min_length=3, max_length=400)]] | None,
    Field(
        default=None,
        max_length=MAX_CHANGES,
        description=(
            "People to add to the attribution opt-out list: an email, or `Name <email>` so "
            "a transcript that shows only the name is covered too. Each stored meeting map "
            "of the namespace then reads them as `Participant`, their name and email out of "
            "its participants, their words kept; so does every later meeting write. Sent "
            "without `preview_sha256` it is a dry run that counts those maps and writes "
            "nothing. An admin's change, refused on MCP."
        ),
    ),
]
OptOutRemoveField = Annotated[
    list[Annotated[str, Field(min_length=3, max_length=EMAIL_MAX_CHARS)]] | None,
    Field(
        default=None,
        max_length=MAX_CHANGES,
        description=(
            "Emails to take off the attribution opt-out list. Maps already rewritten keep "
            "`Participant`. An admin's change, confirmed by `preview_sha256` like an "
            "addition."
        ),
    ),
]
DryRunField = Annotated[
    bool,
    Field(
        default=False,
        description=(
            "Answer the preview of the call's previewed changes (the attribution opt-out "
            "list) with its `preview_sha256`, and write nothing."
        ),
    ),
]
PreviewShaField = Annotated[
    str | None,
    Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description=(
            "The `preview_sha256` the dry run of this same change answered: confirms every "
            "previewed change of the call. A namespace that changed since answers 409 "
            "`PRECONDITION_FAILED`, reason `preview_changed`, and writes nothing."
        ),
    ),
]


class AttributionPreview(BaseModel):
    """What a change to the attribution opt-out list rewrites."""

    meeting_maps: int = Field(
        description="The namespace's stored meeting maps the change rewrites."
    )
    held: int = Field(
        default=0, description="Maps a legal hold keeps, rewritten once it is released."
    )
    mirrored: bool = Field(
        default=False,
        description="Whether maps in mirrored copies are rewritten too; they are not counted.",
    )
    added: int = Field(default=0, description="People the change adds to the list.")
    removed: int = Field(default=0, description="People the change takes off the list.")
    preview_sha256: str = Field(
        default="",
        description="Send it back to confirm the change; '' on the answer that wrote it.",
    )


class OptOutEntryOut(BaseModel):
    """One person on the list, as an administrator recognizes them."""

    hint: str = Field(description="The email masked: its first character and its domain.")
    added_at: datetime


AttributionPreviewField = Annotated[
    AttributionPreview | None,
    Field(
        default=None,
        description=(
            "The count of a change to the attribution opt-out list: the dry run's, with the "
            "`preview_sha256` that confirms it, or the confirmed change's. Null when the "
            "call changes no list."
        ),
    ),
]
OptOutReadField = Annotated[
    list[OptOutEntryOut] | None,
    Field(
        default=None,
        description=(
            "The attribution opt-out list, oldest first; null unless the caller administers "
            "the namespace."
        ),
    ),
]

__all__ = [
    "AttributionPreview",
    "AttributionPreviewField",
    "DryRunField",
    "OptOutAddField",
    "OptOutEntryOut",
    "OptOutReadField",
    "OptOutRemoveField",
    "PreviewShaField",
]
