"""The identity providers' signing keys (`server.auth.issuer_keys`): fetched at first use,
shared, refreshed in the background, bounded, and vetted for an org's own connection."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from server.auth import issuer_keys
from server.auth.jwt import AuthUnavailable, TokenError, _fetch_end_user_key, verify_token
from server.settings import settings
from tests import end_user_issuer

URL = "https://idp.example/jwks"
_PRIVATE, _PUBLIC = end_user_issuer.new_key()


def _jwk(public_key: Any, kid: str, **extra: Any) -> dict[str, Any]:
    algorithm = pyjwt.algorithms.RSAAlgorithm if isinstance(public_key, rsa.RSAPublicKey) else None
    raw = (algorithm or pyjwt.algorithms.ECAlgorithm).to_jwk(public_key)
    return {**json.loads(raw), "kid": kid, **extra}


def _rsa(bits: int = 2048) -> Any:
    return rsa.generate_private_key(public_exponent=65537, key_size=bits).public_key()


_STRONG = _jwk(load_pem_public_key(_PUBLIC.encode()), end_user_issuer.KID)


@pytest.fixture(autouse=True)
def _cold(monkeypatch: pytest.MonkeyPatch) -> Any:
    clock = [1000.0]
    monkeypatch.setattr(issuer_keys, "_now", lambda: clock[0])
    issuer_keys.clear()
    yield clock
    issuer_keys.clear()


def _serving(monkeypatch: pytest.MonkeyPatch, *answers: Any) -> list[str]:
    """`_read` answering each fetch with the next of `answers` (a key set, or an
    exception to raise); returns the URLs fetched."""
    fetched: list[str] = []
    queue = list(answers)

    async def read(url: str, tenant: bool, headers: dict[str, str]) -> dict[str, Any]:
        fetched.append(url)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return issuer_keys.keys_of(answer)

    monkeypatch.setattr(issuer_keys, "_read", read)
    return fetched


def test_a_set_is_fetched_at_its_first_use_and_callers_waiting_share_the_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    fetched: list[str] = []

    async def read(url: str, tenant: bool, headers: dict[str, str]) -> dict[str, Any]:
        fetched.append(url)
        started.set()
        await asyncio.sleep(0.01)
        return issuer_keys.keys_of({"keys": [_STRONG]})

    monkeypatch.setattr(issuer_keys, "_read", read)

    async def run() -> list[Any]:
        return await asyncio.gather(
            *(issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False) for _ in range(5))
        )

    found = asyncio.run(run())
    assert fetched == [URL]
    assert all(k is not None for k in found)


def test_a_caller_that_gives_up_leaves_the_fetch_to_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def read(url: str, tenant: bool, headers: dict[str, str]) -> dict[str, Any]:
        await release.wait()
        return issuer_keys.keys_of({"keys": [_STRONG]})

    monkeypatch.setattr(issuer_keys, "_read", read)

    async def run() -> Any:
        first = asyncio.create_task(issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=True))
        second = asyncio.create_task(issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=True))
        await asyncio.sleep(0)
        first.cancel()
        release.set()
        return await second

    assert asyncio.run(run()) is not None


def test_an_old_set_serves_its_use_while_it_is_fetched_again(
    monkeypatch: pytest.MonkeyPatch, _cold: list[float]
) -> None:
    rotated = _jwk(_rsa(), "next")
    fetched = _serving(monkeypatch, {"keys": [_STRONG]}, {"keys": [rotated]})

    async def run() -> tuple[Any, Any]:
        await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)
        _cold[0] += settings.jwt_end_user_jwks_refresh_seconds
        old = await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)
        await asyncio.sleep(0.01)  # the background fetch lands
        return old, issuer_keys.held_key(URL, "next")

    old, new = asyncio.run(run())
    assert old is not None and new is not None
    assert fetched == [URL, URL]
    assert issuer_keys.held_key(URL, end_user_issuer.KID) is None  # the issuer removed it


def test_an_unknown_kid_fetches_at_once_for_a_sign_in_and_once_per_bound_for_a_bearer(
    monkeypatch: pytest.MonkeyPatch, _cold: list[float]
) -> None:
    fetched = _serving(monkeypatch, {"keys": [_STRONG]})

    async def run() -> None:
        await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)
        assert await issuer_keys.key_for(URL, "nope", sign_in=True) is None
        assert len(fetched) == 2  # a sign-in's ID token fetches again at once
        assert await issuer_keys.key_for(URL, "nope", sign_in=False) is None
        assert len(fetched) == 2  # a bearer token waits out the bound
        _cold[0] += issuer_keys.UNKNOWN_KID_S
        assert await issuer_keys.key_for(URL, "nope", sign_in=False) is None
        assert len(fetched) == 3

    asyncio.run(run())


def test_a_failed_fetch_keeps_the_last_keys_until_they_are_stale(
    monkeypatch: pytest.MonkeyPatch, _cold: list[float]
) -> None:
    _serving(monkeypatch, {"keys": [_STRONG]}, httpx.ConnectError("down"))

    async def run() -> None:
        await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)
        _cold[0] += settings.jwt_end_user_jwks_refresh_seconds
        assert await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False) is not None
        await asyncio.sleep(0.01)
        assert issuer_keys.held_key(URL, end_user_issuer.KID) is not None
        _cold[0] += settings.identity_provider_keys_stale_s
        with pytest.raises(issuer_keys.KeysUnavailable):
            await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)

    asyncio.run(run())


def test_a_first_fetch_that_fails_refuses_and_a_bearer_retries_it_once_per_bound(
    monkeypatch: pytest.MonkeyPatch, _cold: list[float]
) -> None:
    fetched = _serving(monkeypatch, httpx.ConnectError("down"), {"keys": [_STRONG]})

    async def run() -> None:
        for _ in range(2):
            with pytest.raises(issuer_keys.KeysUnavailable):
                await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False)
        assert len(fetched) == 1
        _cold[0] += issuer_keys.UNKNOWN_KID_S
        assert await issuer_keys.key_for(URL, end_user_issuer.KID, sign_in=False) is not None

    asyncio.run(run())


def test_only_strong_signing_keys_with_a_kid_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    curve = ec.generate_private_key(ec.SECP256R1()).public_key()
    keys = issuer_keys.keys_of(
        {
            "keys": [
                _STRONG,
                _jwk(_rsa(1024), "short"),
                _jwk(_rsa(), "for-encryption", use="enc"),
                {k: v for k, v in _jwk(_rsa(), "x").items() if k != "kid"},
                {"kty": "oct", "kid": "shared", "k": "c2VjcmV0"},
                _jwk(curve, "ec"),
                "not a key",
            ]
        }
    )
    assert sorted(keys) == ["ec", end_user_issuer.KID]
    many = issuer_keys.keys_of(
        {"keys": [{**_STRONG, "kid": f"k{i}"} for i in range(issuer_keys.MAX_KEYS + 5)]}
    )
    assert len(many) == issuer_keys.MAX_KEYS
    with pytest.raises(ValueError):
        issuer_keys.keys_of({"no": "keys"})


def _jwks_url_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "jwt_end_user_issuers_json",
        end_user_issuer.issuers_setting(_PUBLIC, keys={}, jwks_url=URL),
    )


def _token() -> str:
    return end_user_issuer.mint("acme", "u-1", private_pem=_PRIVATE)


def test_an_end_user_token_waits_for_its_issuers_keys_then_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _jwks_url_issuer(monkeypatch)
    with pytest.raises(AuthUnavailable):
        verify_token(_token())  # nothing fetched: retry, never admitted
    fetched = _serving(monkeypatch, {"keys": [_STRONG]})
    asyncio.run(_fetch_end_user_key(end_user_issuer.ISSUER, end_user_issuer.KID))
    assert verify_token(_token()).subject == "user:u-1"
    asyncio.run(_fetch_end_user_key(end_user_issuer.ISSUER, end_user_issuer.KID))
    assert fetched == [URL]  # held: no fetch per token


def test_an_end_user_token_never_verifies_with_a_federated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _jwks_url_issuer(monkeypatch)
    other_private, other_public = end_user_issuer.new_key()
    monkeypatch.setattr(settings, "jwt_public_keys_json", json.dumps({"gw": other_public}))
    federated = _jwk(load_pem_public_key(other_public.encode()), "leaked")
    _serving(monkeypatch, {"keys": [_STRONG, federated]})
    asyncio.run(_fetch_end_user_key(end_user_issuer.ISSUER, end_user_issuer.KID))
    assert issuer_keys.held_key(URL, "leaked").federated  # type: ignore[union-attr]
    leaked = end_user_issuer.mint("acme", "u-1", private_pem=other_private)
    leaked = pyjwt.encode(
        pyjwt.decode(leaked, options={"verify_signature": False}),
        other_private,
        algorithm="RS256",
        headers={"kid": "leaked"},
    )
    with pytest.raises(TokenError, match="is not a key"):
        verify_token(leaked)


def _transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )


def test_a_reply_past_the_size_bound_or_a_redirect_serves_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [
        httpx.Response(200, content=b" " * (issuer_keys.MAX_BYTES + 1)),
        httpx.Response(302, headers={"location": "https://elsewhere.example/jwks"}),
    ]
    _transport(monkeypatch, lambda request: replies.pop(0))
    for _ in range(2):
        with pytest.raises(ValueError):
            asyncio.run(issuer_keys._read(URL, False, {}))


def test_an_org_connections_keys_are_fetched_from_the_vetted_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import webhooks

    asked: list[tuple[str, tuple[str, ...]]] = []
    verdict = ["", "203.0.113.7", "idp.example", "idp.example"]

    async def pinned(url: str, *, schemes: tuple[str, ...]) -> tuple[str, str, str, str]:
        asked.append((url, schemes))
        return verdict[0], "https://203.0.113.7/jwks", verdict[2], verdict[3]

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"keys": [_STRONG]})

    monkeypatch.setattr(webhooks, "pinned_target", pinned)
    _transport(monkeypatch, handler)
    keys = asyncio.run(issuer_keys._read(URL, True, {}))
    assert list(keys) == [end_user_issuer.KID]
    assert asked == [(URL, ("https",))]
    assert str(seen[0].url) == "https://203.0.113.7/jwks"
    assert seen[0].headers["host"] == "idp.example"
    assert seen[0].extensions["sni_hostname"] == "idp.example"
    verdict[0] = "the host resolves to a private address"
    with pytest.raises(issuer_keys.RefusedAddress, match="private address"):
        asyncio.run(issuer_keys._read(URL, True, {}))
    assert len(seen) == 1  # a refused address is never called


def test_the_key_sets_a_process_holds_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_identity_cache_orgs", 3)
    _serving(monkeypatch, {"keys": [_STRONG]})

    async def run() -> None:
        for i in range(10):
            await issuer_keys.key_for(f"https://idp{i}.example/jwks", "k", sign_in=True)

    asyncio.run(run())
    assert len(issuer_keys._sets) == 3
