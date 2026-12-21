"""Each identity provider's signing keys, one set per JWKS URL in a process: the keys that
verify the deployment's own sign-in ID tokens, an org sign-in connection's, a machine
trust's workload tokens and an end-user issuer's tokens.

A set is fetched at its first use, never at boot, so a process fetches only the issuers
whose tokens it sees. One fetch of a URL runs at a time; the callers waiting share it,
and a caller that gives up leaves it running for the others. A set older than
`jwt_end_user_jwks_refresh_seconds` is fetched again at its next use while the old set
serves that use, so a key the issuer removed stops verifying within that period plus one
use. A token whose `kid` the set lacks fetches again: at once for a sign-in's ID token,
which answers Loom's own token request, so no caller picks its key id; at most once per
`UNKNOWN_KID_S` per URL for a bearer token, which anyone can send. A failed fetch is tried
again at the next use under the same rules, and the last keys keep serving until
`identity_provider_keys_stale_s` after the last fetch that worked; past that, the issuer's
tokens answer 503 (`KeysUnavailable`).

A process holds at most `org_identity_cache_orgs` sets, the least recently used dropped
first, and none past `identity_provider_keys_stale_s` after it was last stored. A reply's
first `MAX_KEYS` keys are read. A key with no `kid`, one for another use than signing, a
symmetric key and an RSA key under 2048 bits are dropped. A key that is also a federated
key (`jwt_public_keys_json`) is marked, and an end-user token never verifies with it.

Every call Loom makes to an identity provider, these fetches and `server.auth.oidc`'s,
goes through `request`: the whole call, its reply read included, ends at
`identity_provider_timeout_s`, its reply is read up to `MAX_BYTES`, and no redirect is
followed. A URL an org admin set (`tenant`) is called only over https at a public address,
vetted at each call and connected to as vetted (`webhooks.pinned_target`), and its reply is
asked for and taken only uncompressed, so `MAX_BYTES` bounds what is held in memory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Mapping
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from server.clients._http import new_client
from server.core.capped_body import read_capped
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the bound on a bearer token's unknown-kid fetches, PyJWT's own cooldown
UNKNOWN_KID_S = 30.0
# not a setting: a guard against a hostile reply; a real key set is a few kilobytes
MAX_BYTES = 1 << 20
# not a setting: a guard against a hostile reply; a provider publishes a handful of keys
MAX_KEYS = 100
_MIN_RSA_BITS = 2048


class KeysUnavailable(Exception):
    """The issuer's keys could not be fetched, and none fresh enough are held."""


class RefusedAddress(httpx.ConnectError):
    """A tenant's URL that is not https, or whose host resolves to an address that is not
    public: Loom does not call it."""


@dataclasses.dataclass(frozen=True)
class Key:
    key: Any
    federated: bool = False


@dataclasses.dataclass
class _Set:
    keys: dict[str, Key]
    fetched_at: float | None  # the last fetch that worked (monotonic); None before one
    tried_at: float  # the last fetch started
    warned: bool = False  # a failed fetch was logged; the next that works clears it


# (url, tenant) -> its keys. A tenant's URL is an org admin's choice, so the sets are bounded.
_sets: TtlCache[tuple[str, bool], _Set] = TtlCache(
    lambda: settings.identity_provider_keys_stale_s,
    name="auth.issuer_keys",
    maxsize=lambda: settings.org_identity_cache_orgs,
)
# (url, tenant) -> the fetch running for it.
_fetching: dict[tuple[str, bool], asyncio.Task[None]] = {}

# Test seam: the clock.
_now = time.monotonic


async def key_for(
    url: str,
    kid: str,
    *,
    sign_in: bool,
    tenant: bool = False,
    headers: Mapping[str, str] | None = None,
) -> Key | None:
    """The key of `kid` in the set at `url`, fetched as the module docstring says; None
    when the set has no such key. Raises KeysUnavailable when no set serves."""
    slot = (url, tenant)
    held = _sets.get(slot)
    if held is None or held.fetched_at is None:
        # No set yet: wait for one, joining a fetch under way. After a failed fetch a bearer
        # token starts another at most once per UNKNOWN_KID_S.
        tried_recently = held is not None and _now() - held.tried_at < UNKNOWN_KID_S
        if sign_in or _running(slot) or not tried_recently:
            await _fetch(slot, headers)
    elif _now() - held.fetched_at > settings.identity_provider_keys_stale_s:
        await _fetch(slot, headers)  # too old to serve: this use waits for the fetch
    elif _now() - held.fetched_at >= settings.jwt_end_user_jwks_refresh_seconds:
        _start(slot, headers)  # the old set serves this use
    held = _usable(slot)
    found = held.keys.get(kid)
    if found is None and (sign_in or _now() - held.tried_at >= UNKNOWN_KID_S):
        await _fetch(slot, headers)
        found = _usable(slot).keys.get(kid)
    return found


def held_key(url: str, kid: str) -> Key | None:
    """The key of `kid` in the set this process holds for `url`, with no fetch: for a
    caller that fetched it first (`key_for`). Raises KeysUnavailable when no set serves."""
    return _usable((url, False)).keys.get(kid)


def _usable(slot: tuple[str, bool]) -> _Set:
    held = _sets.get(slot)
    if held is None or held.fetched_at is None:
        raise KeysUnavailable(f"the keys at {slot[0]} are not fetched yet; retry shortly")
    if _now() - held.fetched_at > settings.identity_provider_keys_stale_s:
        raise KeysUnavailable(f"the keys at {slot[0]} could not be fetched for too long")
    return held


def _running(slot: tuple[str, bool]) -> asyncio.Task[None] | None:
    """The fetch of `slot` under way on this event loop, if any."""
    task = _fetching.get(slot)
    return task if task is not None and task.get_loop() is asyncio.get_running_loop() else None


async def _fetch(slot: tuple[str, bool], headers: Mapping[str, str] | None) -> None:
    # Shielded: a caller cancelled while waiting leaves the fetch to the others.
    await asyncio.shield(_start(slot, headers))


def _start(slot: tuple[str, bool], headers: Mapping[str, str] | None) -> asyncio.Task[None]:
    if (running := _running(slot)) is not None:
        return running
    held = _sets.get(slot) or _Set({}, None, _now())
    held.tried_at = _now()
    _sets.put(slot, held)
    task = asyncio.get_running_loop().create_task(_load(slot, dict(headers or {})))
    _fetching[slot] = task
    task.add_done_callback(
        lambda t: _fetching.pop(slot, None) if _fetching.get(slot) is t else None
    )
    return task


async def _load(slot: tuple[str, bool], headers: dict[str, str]) -> None:
    url, tenant = slot
    try:
        keys = await _read(url, tenant, headers)
    except Exception as e:  # noqa: BLE001 — a failed fetch keeps the last keys; the next use tries again
        held = _sets.get(slot)
        if held is not None and not held.warned:
            held.warned = True
            log.warning("issuer keys: %s not fetched: %s: %s", url, type(e).__name__, e)
        return
    held = _sets.get(slot)
    _sets.put(slot, _Set(keys, _now(), held.tried_at if held else _now()))


async def _read(url: str, tenant: bool, headers: dict[str, str]) -> dict[str, Key]:
    response = await request("GET", url, tenant=tenant, headers=headers)
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    return keys_of(response.json())


async def request(
    method: str,
    url: str,
    *,
    tenant: bool,
    headers: Mapping[str, str] | None = None,
    data: Mapping[str, str] | None = None,
) -> httpx.Response:
    """One call to an identity provider, as the module docstring says. Raises
    RefusedAddress for a tenant's URL that is refused, httpx.TimeoutException for a call
    past `identity_provider_timeout_s`, and ValueError for a reply past `MAX_BYTES` or a
    tenant's compressed reply."""
    timeout = settings.identity_provider_timeout_s
    try:
        # httpx's timeout bounds each read; this bounds the whole call.
        async with asyncio.timeout(timeout):
            return await _call(method, url, tenant, dict(headers or {}), data, timeout)
    except TimeoutError as e:
        raise httpx.TimeoutException(
            f"the identity provider did not answer within {timeout} s"
        ) from e


async def _call(
    method: str,
    url: str,
    tenant: bool,
    sent: dict[str, str],
    data: Mapping[str, str] | None,
    per_read_s: float,
) -> httpx.Response:
    from server.core import webhooks

    target, extensions = url, {}
    if tenant:
        refusal, target, host, server_name = await webhooks.pinned_target(url, schemes=("https",))
        if refusal:
            raise RefusedAddress(f"the identity provider's URL is refused: {refusal}")
        if host:
            sent["Host"] = host
        if server_name:
            extensions["sni_hostname"] = server_name
        # httpx inflates a whole network read before read_capped counts it.
        sent["Accept-Encoding"] = "identity"
    async with (
        new_client(timeout=per_read_s, follow_redirects=False) as client,
        client.stream(method, target, headers=sent, data=data, extensions=extensions) as response,
    ):
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if tenant and encoding not in ("", "identity"):
            raise ValueError("the identity provider's reply is compressed")
        body = await read_capped(response, MAX_BYTES)
    if body is None:
        raise ValueError(f"the identity provider's reply is larger than {MAX_BYTES} bytes")
    # The body is decoded already: only its type goes with it.
    kept = {"content-type": response.headers.get("content-type", "")}
    return httpx.Response(
        response.status_code, headers=kept, content=body, request=response.request
    )


def keys_of(document: object) -> dict[str, Key]:
    """The signing keys of a JWKS document, by kid, past the module docstring's drops."""
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("the reply is not a key set")
    federated = settings.federated_key_numbers()
    found: dict[str, Key] = {}
    for raw in document["keys"][:MAX_KEYS]:
        if not isinstance(raw, dict) or raw.get("use") not in (None, "sig"):
            continue
        try:
            jwk = jwt.PyJWK(raw)
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            continue  # a key no algorithm here takes
        if not isinstance(jwk.key_id, str) or not jwk.key_id or not _strong(jwk.key):
            continue
        found[jwk.key_id] = Key(jwk.key, _numbers(jwk.key) in federated)
    return found


def _strong(key: Any) -> bool:
    if isinstance(key, (bytes, str)):  # a symmetric (`oct`) key
        return False
    return not isinstance(key, rsa.RSAPublicKey) or key.key_size >= _MIN_RSA_BITS


def _numbers(key: Any) -> Any:
    try:
        return key.public_numbers()
    except Exception:  # noqa: BLE001 — a key with no numbers matches none
        return None


def clear() -> None:
    """Test seam: forget every key set."""
    _sets.clear()
    _fetching.clear()
