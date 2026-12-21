"""person.alias_add / person.alias_remove / person.alias_confirm handlers: a person's
email aliases (`server.auth.alias_rows`).

An org admin enters an alias for a person with an active account and a verified email,
`pending`, and removes one whatever the state of the person's account. Only the person proves
it: `alias_confirm` answers the person's own sign-in session, over HTTP, a ticket the
dashboard posts to the proof page (`server.auth.alias_proof`). An alias id that is not one of
the caller's own pending aliases is answered as a missing one.
"""

from __future__ import annotations

from server.auth import alias_proof, alias_rows, aliases
from server.auth.context import current_auth
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.core.listed_names import quoted_name
from server.identity.api.models_aliases import (
    AliasAddInput,
    AliasAddOutput,
    AliasConfirmInput,
    AliasConfirmOutput,
    AliasRemoveInput,
    AliasRemoveOutput,
    PersonAlias,
)
from server.identity.app import me_callers
from server.identity.app.org_admin import caller, one_org
from server.observability import invocation

_NOT_THE_PERSON = (
    "only the person confirms their alias, from their own sign-in session in the dashboard "
    "(Settings → Connected accounts)"
)


def entry(row: alias_rows.AliasRow) -> PersonAlias:
    return PersonAlias(
        alias_id=row.alias_id,
        address=row.address,
        state=row.state,  # type: ignore[arg-type]
        origin=row.origin,  # type: ignore[arg-type]
        proved_at=row.proved_at,
    )


def _address(value: str) -> str:
    address = value.lower()
    if why := alias_rows.address_refusal(address):
        raise ValidationError(f"{quoted_name(value)}: {why}")
    return address


async def _person(org: str, person: str) -> str:
    """The login handle of the active account with a verified email that `person` names (its
    handle or that email)."""
    handle = await aliases.verified_owner(org, person)
    if handle is None:
        raise NotFoundError(
            f"{quoted_name(person)} names no person in org {quoted_name(org)} with an active "
            "account and a verified email"
        )
    return handle


async def handle_add(input: AliasAddInput) -> AliasAddOutput:
    one_org(input.org)
    address = _address(input.address)
    person = await _person(input.org, input.person)
    row, changed = await alias_rows.claim(input.org, person, address, entered_by=caller()[0])
    return AliasAddOutput(person=person, alias=entry(row), changed=changed)


async def handle_remove(input: AliasRemoveInput) -> AliasRemoveOutput:
    one_org(input.org)
    row = await alias_rows.remove(input.org, input.person, input.address)
    return AliasRemoveOutput(removed=row is not None)


async def handle_confirm(input: AliasConfirmInput) -> AliasConfirmOutput:
    auth = current_auth()
    person = alias_proof.person_of(auth)
    if not person or auth is None or auth.org != input.org:
        raise AuthInsufficientError(_NOT_THE_PERSON)
    if invocation.call_transport() != "http":
        raise AuthInsufficientError(_NOT_THE_PERSON)
    await alias_rows.require_fleet()
    mine = await alias_rows.own(input.org, await me_callers.lowered_aliases(input.org, person))
    row = next(
        (r for r in mine if r.alias_id == input.alias_id and r.state == alias_rows.PENDING), None
    )
    if row is None:
        raise NotFoundError("no pending alias of yours has this id")
    return AliasConfirmOutput(
        ticket=alias_proof.ticket(input.org, row.person, row.alias_id),
        expires_in_s=alias_proof.TICKET_TTL_S,
    )
