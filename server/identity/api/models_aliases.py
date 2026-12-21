"""person.alias_add / person.alias_remove / person.alias_confirm: wire models.

An alias is an extra email address of a person. An org admin enters it, and it admits
nothing until the person proves it by signing in with it at the identity provider; then a
grant or an item's access list that names the address admits the person.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

_ORG = "The org of the person: the caller's own."
_PERSON = "The person: their login name, or an email address their account verified."
_HOLDER = (
    "The person: their login name, or an email address of their account, whatever the "
    "account's state."
)
_ADDRESS = "The alias, an email address; stored in lower case."


class PersonAlias(BaseModel):
    alias_id: str = Field(description="The alias's id: what person.alias_confirm names.")
    address: str = Field(description="The alias, in lower case.")
    state: Literal["pending", "verified", "removed"] = Field(
        description=(
            "pending: entered, admits nothing until the person proves it; verified: proved, "
            "a list naming it admits the person; removed: admits nothing."
        )
    )
    origin: Literal["admin", "directory"] = Field(
        description="admin: an org admin entered it; directory: the org's directory lists it."
    )
    proved_at: datetime | None = Field(
        default=None, description="When the person proved it; None while pending."
    )


class AliasAddInput(BaseModel):
    """Enter an email alias for a person, pending until the person proves it by signing in
    with it at the identity provider."""

    org: str = Field(description=_ORG)
    person: str = Field(min_length=1, max_length=320, description=_PERSON)
    address: str = Field(min_length=3, max_length=320, description=_ADDRESS)


class AliasAddOutput(BaseModel):
    person: str = Field(description="The person's login name.")
    alias: PersonAlias
    changed: bool = Field(
        description="False when the person already held the alias: it keeps its state."
    )


class AliasRemoveInput(BaseModel):
    """Remove a person's email alias; a list naming the address admits them no longer."""

    org: str = Field(description=_ORG)
    person: str = Field(min_length=1, max_length=320, description=_HOLDER)
    address: str = Field(min_length=3, max_length=320, description=_ADDRESS)


class AliasRemoveOutput(BaseModel):
    removed: bool = Field(description="False when the person held no such alias.")


class AliasConfirmInput(BaseModel):
    """Start the proof of one of the caller's own pending aliases: the dashboard posts the
    answered ticket to the server's alias confirmation page, which asks the identity
    provider to sign in with the alias."""

    org: str = Field(description="The caller's org.")
    alias_id: str = Field(min_length=1, max_length=64, description="The pending alias's id.")


class AliasConfirmOutput(BaseModel):
    ticket: str = Field(
        description="The sealed start of the proof, posted as the form field `ticket`."
    )
    expires_in_s: int = Field(description="Seconds the ticket starts a proof for.")
