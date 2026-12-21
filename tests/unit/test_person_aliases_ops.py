"""The `person.alias_*` handlers and `GET /v1/me/aliases`: an org admin enters and removes
a person's aliases, only the person's own sign-in session over HTTP starts a proof, and an
alias id that is not the caller's own pending alias answers as a missing one."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import alias_proof, alias_rows, aliases
from server.auth.alias_rows import AliasRow
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.identity.api.models_aliases import AliasAddInput, AliasConfirmInput, AliasRemoveInput
from server.identity.app import me_callers, me_routes
from server.identity.app import person_aliases as h
from server.observability import invocation
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio


def row(address: str, state: str = "pending") -> AliasRow:
    return AliasRow(
        org="acme",
        person="lee",
        address=address,
        origin="admin",
        state=state,
        entered_by="op",
        proved_at=None,
        version=1,
    )


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """lee's account answers to `lee` and `lee@example.com`; lee holds one pending and one
    verified alias; the claims and removals asked are recorded."""
    seen: dict[str, Any] = {"claims": [], "removals": []}

    async def owner(org: str, subject: str, **_: Any) -> str | None:
        return "lee" if subject.lower() in ("lee", "lee@example.com") else None

    async def own(org: str, persons: Any) -> list[AliasRow]:
        held = [row("lee2@example.com"), row("lee3@example.com", "verified")]
        return held if "lee" in {p.lower() for p in persons} else []

    async def claim(org: str, person: str, address: str, **kw: Any) -> tuple[AliasRow, bool]:
        seen["claims"].append((org, person, address, kw))
        held = next((r for r in await own(org, [person]) if r.address == address), None)
        return (held, False) if held is not None else (row(address), True)

    async def remove(org: str, person: str, address: str) -> AliasRow | None:
        seen["removals"].append((org, person, address))
        return row(address, "removed") if address == "lee2@example.com" else None

    async def spellings(org: str, subject: str) -> list[str]:
        return ["lee", "lee@example.com"]

    monkeypatch.setattr(aliases, "verified_owner", owner)
    monkeypatch.setattr(alias_rows, "own", own)
    monkeypatch.setattr(alias_rows, "claim", claim)
    monkeypatch.setattr(alias_rows, "remove", remove)
    monkeypatch.setattr(me_callers, "lowered_aliases", spellings)
    return seen


async def test_an_admin_enters_a_pending_alias_for_the_persons_handle(
    directory: dict[str, Any],
) -> None:
    with acting_as(principal("org_admin", subject="op")):
        out = await h.handle_add(
            AliasAddInput(org="acme", person="Lee@Example.com", address="New@Example.com")
        )
    assert out.person == "lee" and out.changed and out.alias.state == "pending"
    ((org, person, address, kw),) = directory["claims"]
    assert (org, person, address) == ("acme", "lee", "new@example.com")
    assert kw == {"entered_by": "op"}


async def test_an_alias_the_person_holds_is_answered_unchanged(directory: dict[str, Any]) -> None:
    with acting_as(principal("org_admin", subject="op")):
        out = await h.handle_add(
            AliasAddInput(org="acme", person="lee", address="LEE3@example.com")
        )
    assert not out.changed and out.alias.state == "verified"
    # The claim alone reads the person's aliases: the handler reads none first.
    assert [c[:3] for c in directory["claims"]] == [("acme", "lee", "lee3@example.com")]


async def test_alias_writes_and_proofs_wait_for_the_whole_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Until every live process runs the migration that reads aliases, an entry, a removal
    and a proof's ticket answer 503 `rollout_incomplete` and write nothing."""
    from server.auth import machines
    from server.core.errors import OverloadedError

    async def behind(ch: Any, migration: int) -> bool:
        assert migration == alias_rows.ALIASES_MIGRATION
        return False

    async def held(org: str, persons: Any) -> list[AliasRow]:
        return [row("lee2@example.com")]

    async def owner(org: str, subject: str, **_: Any) -> str | None:
        return "lee"

    monkeypatch.setattr(machines, "fleet_at", behind)
    monkeypatch.setattr(alias_rows, "own", held)
    monkeypatch.setattr(aliases, "verified_owner", owner)
    monkeypatch.setattr(alias_rows, "get_client", lambda: RecordingCH(strict=False))
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    session = principal(
        "viewer",
        subject="lee",
        service_account=False,
        session_id="s1",
        first_party=True,
        issued_at=1,
    )
    with acting_as(principal("org_admin", subject="op")):
        with pytest.raises(OverloadedError) as add:
            await h.handle_add(AliasAddInput(org="acme", person="lee", address="n@example.com"))
        with pytest.raises(OverloadedError):
            await h.handle_remove(
                AliasRemoveInput(org="acme", person="lee", address="lee2@example.com")
            )
    with acting_as(session), invocation.bind({"transport": "http"}):
        with pytest.raises(OverloadedError):
            await h.handle_confirm(
                AliasConfirmInput(org="acme", alias_id=row("lee2@example.com").alias_id)
            )
    assert add.value.extra["reason"] == "rollout_incomplete"


async def test_an_unknown_person_or_an_address_that_is_no_email_is_refused(
    directory: dict[str, Any],
) -> None:
    with pytest.raises(NotFoundError):
        await h.handle_add(AliasAddInput(org="acme", person="kim", address="k@example.com"))
    with pytest.raises(ValidationError):
        await h.handle_add(AliasAddInput(org="acme", person="lee", address="not an address"))
    assert directory["claims"] == []


async def test_a_removal_says_whether_the_person_held_the_alias(directory: dict[str, Any]) -> None:
    with acting_as(principal("org_admin", subject="op")):
        assert (
            await h.handle_remove(
                AliasRemoveInput(org="acme", person="lee", address="lee2@example.com")
            )
        ).removed
        assert not (
            await h.handle_remove(
                AliasRemoveInput(org="acme", person="lee", address="x@example.com")
            )
        ).removed
    assert directory["removals"][0] == ("acme", "lee", "lee2@example.com")


async def test_a_removal_needs_no_active_account(
    directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alias of a person deactivated since, or whose email is no longer verified, still
    comes off: the handler hands the name as given to the removal, which reads the person's
    account in any state."""

    async def departed(org: str, subject: str, **_: Any) -> str | None:
        raise AssertionError("a removal looked for an active account")

    monkeypatch.setattr(aliases, "verified_owner", departed)
    with acting_as(principal("org_admin", subject="op")):
        out = await h.handle_remove(
            AliasRemoveInput(org="acme", person="Lee@Example.com", address="lee2@example.com")
        )
    assert out.removed
    assert directory["removals"] == [("acme", "Lee@Example.com", "lee2@example.com")]


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    async def ready() -> None:
        return None

    monkeypatch.setattr(alias_rows, "require_fleet", ready)
    return principal(
        "viewer",
        subject="lee",
        service_account=False,
        session_id="s1",
        first_party=True,
        issued_at=1,
    )


async def test_the_persons_own_session_gets_a_ticket_for_their_pending_alias(
    directory: dict[str, Any], person: Any
) -> None:
    wanted = row("lee2@example.com").alias_id
    with acting_as(person), invocation.bind({"transport": "http"}):
        out = await h.handle_confirm(AliasConfirmInput(org="acme", alias_id=wanted))
    assert out.expires_in_s == alias_proof.TICKET_TTL_S
    assert alias_proof._opened(out.ticket) == {"org": "acme", "person": "lee", "alias_id": wanted}


async def test_another_alias_id_answers_as_missing(directory: dict[str, Any], person: Any) -> None:
    verified = row("lee3@example.com", "verified").alias_id
    others = alias_rows.alias_id("acme", "kim", "kim2@example.com")
    with acting_as(person), invocation.bind({"transport": "http"}):
        for alias_id in (verified, others, "0" * 32):
            with pytest.raises(NotFoundError) as missing:
                await h.handle_confirm(AliasConfirmInput(org="acme", alias_id=alias_id))
            assert str(missing.value) == "no pending alias of yours has this id"


async def test_no_token_but_the_persons_own_session_over_http_starts_a_proof(
    directory: dict[str, Any], person: Any
) -> None:
    wanted = row("lee2@example.com").alias_id
    minted = principal(
        "viewer", subject="lee", service_account=False, session_id="s1", creator="lee"
    )
    for auth, transport in ((person, "mcp"), (person, ""), (minted, "http")):
        with acting_as(auth), invocation.bind({"transport": transport}):
            with pytest.raises(AuthInsufficientError):
                await h.handle_confirm(AliasConfirmInput(org="acme", alias_id=wanted))
    with acting_as(person), invocation.bind({"transport": "http"}):
        with pytest.raises(AuthInsufficientError):
            await h.handle_confirm(AliasConfirmInput(org="beta", alias_id=wanted))


async def test_my_aliases_answer_the_persons_own_and_nobody_elses(
    directory: dict[str, Any], person: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller: list[Any] = [person]

    async def authed(request: Any) -> Any:
        return caller[0]

    monkeypatch.setattr(me_callers, "require_authed_info", authed)
    mine = await me_routes.me_aliases(object())  # type: ignore[arg-type]
    assert [(a["address"], a["state"]) for a in mine["aliases"]] == [  # type: ignore[index]
        ("lee2@example.com", "pending"),
        ("lee3@example.com", "verified"),
    ]
    for other in (
        principal("viewer", subject="sa:bot"),
        principal(
            "viewer", subject="lee", service_account=False, session_id="s1", impersonated_by="op"
        ),
    ):
        caller[0] = other
        assert await me_routes.me_aliases(object()) == {"aliases": []}  # type: ignore[arg-type]
