"""OIDC client for brokered login.

When `settings.oauth_login_provider == "oidc"`, loom delegates the human
sign-in at `/oauth/authorize` to an external identity provider (Okta, Auth0,
Google, Azure AD, Keycloak, …) instead of its own password form. loom stays
the authorization server the MCP client talks to — only the human-login step
redirects to the IdP. loom is a confidential client (client_secret) and sends
PKCE too; `state` guards CSRF and `nonce` guards id_token replay. The verified
email is mapped to a loom account by `server.auth.login.resolve_identity_for_email`.

When the IdP advertises `offline_access`, loom asks for it and keeps the IdP's
refresh token (sealed). Every Loom refresh spends it at the IdP first, so a
user the IdP has deactivated loses Loom at their next refresh.

An org may have its own IdP (`server.auth.org_connections`). Every function here takes
the IdP it calls as a `Provider`: the deployment's (`env`, from the oidc_* settings) or an
org connection's, built from its row, and no setting is read for a connection.

Loom's own calls to the IdP (discovery, token, revocation, UserInfo, its
signing keys) go through `issuer_keys.request`, which ends each within
`identity_provider_timeout_s`, follows no redirect and reads a reply up to
`issuer_keys.MAX_BYTES`. For the deployment's IdP, with
`LOOM_OIDC_BACKCHANNEL_BASE_URL` those to the issuer's host go to that base instead, the
issuer's host in `Host` and its scheme and host as `X-Forwarded-Proto` and
`X-Forwarded-Host`, which an IdP behind a TLS-terminating proxy builds its issuer and
endpoint URLs from (`_route`). A connection's issuer, and every URL its discovery document
names, came from an org admin: each call goes over https to a public address, vetted at
that call and connected to as vetted (`webhooks.pinned_target`), and never through the
back channel. Signing keys come from `server.auth.issuer_keys`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import secrets
from typing import Any, NamedTuple
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import jwt

from server.auth import issuer_keys
from server.core.principals import account_address_refusal
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# (issuer, tenant) -> its discovery document. An org connection's issuer is its admin's
# choice, so the documents are bounded.
_discovery_cache: TtlCache[tuple[str, bool], dict[str, Any]] = TtlCache(
    lambda: settings.auth_oidc_discovery_ttl_s,
    name="auth.oidc_discovery",
    maxsize=lambda: settings.org_identity_cache_orgs,
)


@dataclasses.dataclass(frozen=True)
class Provider:
    """An identity provider Loom signs people in through."""

    issuer: str
    client_id: str
    client_secret: str = dataclasses.field(repr=False)
    # The group whose members sign in as platform admin (the deployment's IdP) or as the
    # org's admin (a connection); '' names none.
    group: str = ""
    # An org connection's: its URLs are vetted at each call, and the back channel is not
    # used.
    tenant: bool = False


def env() -> Provider:
    """The deployment's own IdP, from the oidc_* settings."""
    return Provider(
        settings.oidc_issuer,
        settings.oidc_client_id,
        settings.oidc_client_secret,
        settings.oidc_platform_admin_group,
    )


# What an id_token may be signed with, whichever the IdP lists: asymmetric
# algorithms only, never `none`, nor an HMAC, whose key is the client secret.
ID_TOKEN_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "ES512")


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or ""), parts.port or {"http": 80, "https": 443}.get(scheme)


def _route(url: str) -> tuple[str, dict[str, str]]:
    """Route sign-in calls on the issuer's origin through the configured back channel.

    The headers name the issuer as the browser reaches it: `Host`, and the
    forwarded scheme and host that an IdP behind a TLS-terminating proxy builds
    its issuer and endpoint URLs from. The host carries the issuer's port when
    the URL has one, as Loom's own router sends it, and there is no
    `X-Forwarded-Port`: a provider that appends that header's port to the host
    would otherwise name the port twice.
    """
    base = settings.oidc_backchannel_base_url
    if not base or _origin(url) != _origin(settings.oidc_issuer):
        return url, {}
    to, target = urlsplit(base), urlsplit(url)
    issuer = urlsplit(settings.oidc_issuer)
    host = issuer.netloc.rpartition("@")[2]
    headers = {
        "Host": host,
        "X-Forwarded-Proto": issuer.scheme.lower(),
        "X-Forwarded-Host": host,
    }
    return urlunsplit((to.scheme, to.netloc, target.path, target.query, "")), headers


async def _get(p: Provider, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    routed, sent = (url, {}) if p.tenant else _route(url)
    return await issuer_keys.request(
        "GET", routed, tenant=p.tenant, headers={**sent, **(headers or {})}
    )


async def _post(p: Provider, url: str, data: dict[str, str]) -> httpx.Response:
    routed, sent = (url, {}) if p.tenant else _route(url)
    return await issuer_keys.request("POST", routed, tenant=p.tenant, headers=sent, data=data)


async def _discover(p: Provider | None = None) -> dict[str, Any]:
    """Fetch + cache the IdP's OpenID configuration (endpoints + jwks_uri).

    The document must name the configured issuer (OpenID Discovery §4.3):
    its `issuer` is what id_tokens are checked against, and its endpoints are
    where loom sends the client secret and fetches signing keys.
    """
    p = p or env()
    issuer = p.issuer.rstrip("/")
    cached = _discovery_cache.get((issuer, p.tenant))
    if cached is not None:
        return cached
    r = await _get(p, f"{issuer}/.well-known/openid-configuration")
    r.raise_for_status()
    doc: dict[str, Any] = r.json()
    if str(doc.get("issuer") or "").rstrip("/") != issuer:
        raise ValueError(f"discovery issuer {doc.get('issuer')!r} is not {issuer!r}")
    _discovery_cache.put((issuer, p.tenant), doc)
    return doc


# The whole IdP leg of a Loom refresh (discovery and the token call): the
# SDK waits longer than this for a refresh, so it never gives up on one the
# server is still answering. A platform-admin group check's key fetch and
# UserInfo read run after it, under `oauth._REFRESH_DEADLINE_S`.
_REFRESH_DEADLINE_S = 20


class UpstreamRefused(Exception):
    """The IdP answered a refresh with `invalid_grant`: the user's IdP session
    is gone (deactivated, signed out everywhere, token revoked)."""


class UpstreamUnavailable(Exception):
    """The IdP could not answer a refresh (down, a 5xx, a rejected client
    secret, a malformed reply): Loom's or the IdP's problem, not the user's."""


async def build_authorize_url(
    *,
    redirect_uri: str,
    state: str,
    nonce: str,
    code_challenge: str,
    offline: bool,
    provider: Provider | None = None,
    prompt: str = "",
) -> str:
    """The IdP authorize URL loom redirects the browser to (auth-code flow).
    `offline` asks for an IdP refresh token, for a sign-in whose Loom session
    refreshes; `prompt`, when set, is sent as OIDC's `prompt` parameter. With a group
    named (`Provider.group`) it asks for `groups` too,
    which a provider may need before it puts the claim in the ID token. Some IdPs
    reject a scope they don't list, so each only where the discovery document
    advertises it."""
    p = provider or env()
    doc = await _discover(p)
    listed = doc.get("scopes_supported") or []
    scope = "openid email profile"
    if offline and "offline_access" in listed:
        scope += " offline_access"
    if p.group and "groups" in listed:
        scope += " groups"
    params = {
        "response_type": "code",
        "client_id": p.client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if prompt:
        params["prompt"] = prompt
    return f"{doc['authorization_endpoint']}?{urlencode(params)}"


async def _token_request(form: dict[str, str], p: Provider) -> dict[str, Any]:
    doc = await _discover(p)
    r = await _post(
        p,
        str(doc["token_endpoint"]),
        {**form, "client_id": p.client_id, "client_secret": p.client_secret},
    )
    r.raise_for_status()
    tokens = r.json()
    # A success is an object naming the token it issued (RFC 6749 §5.1).
    if (
        not isinstance(tokens, dict)
        or not tokens.get("access_token")
        or not tokens.get("token_type")
    ):
        raise ValueError("the identity provider's token response is not a token response")
    return tokens


async def exchange_code(
    *, code: str, redirect_uri: str, code_verifier: str, provider: Provider | None = None
) -> dict[str, Any]:
    """Exchange the IdP authorization code for tokens (confidential client)."""
    return await _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
        provider or env(),
    )


class Refreshed(NamedTuple):
    """What spending an IdP refresh token returns."""

    refresh_token: str  # the one to keep next (the IdP may rotate it)
    id_token: str  # the ID token the IdP issued with it, unverified; '' when it sent none
    access_token: str  # the access token issued with it, for `with_userinfo`


async def refresh(refresh_token: str, *, provider: Provider | None = None) -> Refreshed:
    """Spend the IdP refresh token. Raises UpstreamRefused for `invalid_grant` and
    UpstreamUnavailable for anything else that goes wrong."""
    try:
        async with asyncio.timeout(_REFRESH_DEADLINE_S):
            tokens = await _token_request(
                {"grant_type": "refresh_token", "refresh_token": refresh_token},
                provider or env(),
            )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400 and error_code(e.response) == "invalid_grant":
            raise UpstreamRefused from e
        raise UpstreamUnavailable(f"HTTP {e.response.status_code}") from e
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError) as e:
        raise UpstreamUnavailable(type(e).__name__) from e
    return Refreshed(
        str(tokens.get("refresh_token") or refresh_token),
        str(tokens.get("id_token") or ""),
        str(tokens["access_token"]),
    )


def error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("error") or "") if isinstance(body, dict) else ""


async def revoke(refresh_token: str, *, provider: Provider | None = None) -> bool:
    """Revoke the IdP refresh token at the IdP's revocation endpoint (RFC 7009)
    when it has one. Best effort: logout has already ended the Loom session.
    False when the IdP could not be asked or did not accept the request, so a
    caller can ask again."""
    if not refresh_token:
        return True
    p = provider or env()
    try:
        endpoint = (await _discover(p)).get("revocation_endpoint")
        if not endpoint:
            return True  # nothing to ask, now or later
        response = await _post(
            p,
            str(endpoint),
            {
                "token": refresh_token,
                "token_type_hint": "refresh_token",
                "client_id": p.client_id,
                "client_secret": p.client_secret,
            },
        )
    except (httpx.HTTPError, ValueError) as e:
        log.warning("oidc: revoking the identity provider's token failed: %s", type(e).__name__)
        return False
    if not response.is_success:
        log.warning("oidc: the identity provider refused a revocation: %s", response.status_code)
    return response.is_success


async def check_callback_issuer(iss: str, *, provider: Provider | None = None) -> bool:
    """RFC 9207: an IdP that names itself on the callback must be the one loom
    sent the user to. Absent is fine (not every IdP sends it)."""
    if not iss:
        return True
    doc = await _discover(provider)
    return iss.rstrip("/") == str(doc["issuer"]).rstrip("/")


# What verifying an ID token raises when discovery or the provider's keys cannot be fetched,
# rather than a token that fails, and what `with_userinfo` raises when the provider's UserInfo
# endpoint is away.
PROVIDER_AWAY = (issuer_keys.KeysUnavailable, httpx.HTTPError, OSError)


async def signing_key(p: Provider, jwks_uri: str, id_token: str) -> Any:
    """The key that signed a sign-in's `id_token`, from `jwks_uri` (`issuer_keys`). Its ID
    tokens come from Loom's own token request, so no caller picks their key id: a key the
    set lacks is fetched at once, and a key rotated in just now verifies."""
    kid = jwt.get_unverified_header(id_token).get("kid")
    # A connection's URL is vetted by the key source at each fetch.
    url, headers = (jwks_uri, {}) if p.tenant else _route(jwks_uri)
    found = await issuer_keys.key_for(
        url, kid if isinstance(kid, str) else "", sign_in=True, tenant=p.tenant, headers=headers
    )
    if found is None:
        raise jwt.InvalidTokenError(f"the identity provider has no signing key {kid!r}")
    return found.key


def id_token_algorithms(doc: dict[str, Any]) -> list[str]:
    """Accept advertised asymmetric algorithms, defaulting to RS256 when none are listed."""
    listed = doc.get("id_token_signing_alg_values_supported")
    if not isinstance(listed, list) or not listed:
        return ["RS256"]
    accepted = [a for a in ID_TOKEN_ALGORITHMS if a in listed]
    if not accepted:
        raise ValueError(
            "the identity provider signs id_tokens with none of " + ", ".join(ID_TOKEN_ALGORITHMS)
        )
    return accepted


async def verify_id_token(
    id_token: str, *, nonce: str, provider: Provider | None = None
) -> dict[str, Any]:
    """Verify the IdP id_token (signature against JWKS with an algorithm the IdP
    lists, iss, aud, exp) and the nonce, returning the claims. Raises on any
    failure."""
    claims = await verify_id_token_without_nonce(id_token, provider=provider)
    if not nonce or not secrets.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise ValueError("id_token nonce mismatch")
    return claims


async def verify_id_token_without_nonce(
    id_token: str, *, provider: Provider | None = None
) -> dict[str, Any]:
    """The claims of an IdP ID token whose signature, issuer, audience and expiry hold;
    `verify_id_token` adds the nonce. A refresh's ID token is checked with this alone: it
    carries the sign-in's nonce or none (OpenID Connect Core 12.2), and it answers Loom's
    own back-channel token request, so no browser can replay one into it."""
    p = provider or env()
    doc = await _discover(p)
    algorithms = id_token_algorithms(doc)
    key = await signing_key(p, str(doc["jwks_uri"]), id_token)
    claims: dict[str, Any] = jwt.decode(
        id_token,
        key,
        algorithms=algorithms,
        audience=p.client_id,
        issuer=doc["issuer"],
        leeway=settings.jwt_leeway_seconds,  # the provider's clock may run ahead of Loom's
        options={"require": ["exp", "iat", "aud", "iss"]},
    )
    return claims


async def with_userinfo(
    claims: dict[str, Any], access_token: str, *, provider: Provider | None = None
) -> dict[str, Any]:
    """Verified ID token `claims`, completed from the provider's UserInfo endpoint when they
    lack `email_verified`, or `groups` while the provider names a group: in the
    code flow a provider may serve the scope claims only there (OpenID Connect Core 5.4), as
    Okta does with `email_verified`. The reply counts only for the ID token's `sub`
    (5.3.2). Where the ID token has no `email_verified`, UserInfo's `email` and
    `email_verified` replace the ID token's address together, so its verification applies
    only to the address it names; `groups` is filled only where the ID token has none. An
    ID token's own `email_verified` or `groups` is never overridden. No subject, no
    endpoint, a refused read or a reply that is not the subject's claims leaves `claims`
    as they are, logged; an unreachable endpoint, a 5xx or a 429 raises one of
    PROVIDER_AWAY."""
    p = provider or env()
    wanted = "email_verified" not in claims or (bool(p.group) and "groups" not in claims)
    if not wanted:
        return claims
    if not claims.get("sub"):  # nothing to bind a reply to: the token is not sent
        log.warning("oidc: the ID token names no subject; its claims stand")
        return claims
    endpoint = (await _discover(p)).get("userinfo_endpoint")
    if not endpoint:
        log.warning("oidc: the provider lists no UserInfo endpoint; the ID token's claims stand")
        return claims
    r = await _get(p, str(endpoint), {"Authorization": f"Bearer {access_token}"})
    if r.status_code >= 500 or r.status_code == 429:  # away or throttled: raised, not a refusal
        r.raise_for_status()
    if r.status_code != 200:
        log.warning("oidc: UserInfo answered %s; the ID token's claims stand", r.status_code)
        return claims
    try:
        info = r.json()
    except ValueError:  # a signed (JWT) reply or a proxy's page
        log.warning("oidc: UserInfo's reply is not JSON; the ID token's claims stand")
        return claims
    if not isinstance(info, dict) or info.get("sub") != claims["sub"]:
        log.warning("oidc: UserInfo's reply is not the ID token subject's; its claims stand")
        return claims
    merged = dict(claims)
    if "email_verified" not in claims and "email" in info:
        merged["email"], merged["email_verified"] = info["email"], info.get("email_verified")
    if "groups" not in claims and "groups" in info:
        merged["groups"] = info["groups"]
    return merged


def in_platform_admin_group(claims: dict[str, Any]) -> bool:
    """Whether verified ID token `claims` of the deployment's IdP, completed from UserInfo,
    list `LOOM_OIDC_PLATFORM_ADMIN_GROUP` in their `groups` claim (`in_group`)."""
    return in_group(claims, settings.oidc_platform_admin_group)


def in_group(claims: dict[str, Any], group: str) -> bool:
    """Whether verified `claims` list `group` in their `groups` claim, exactly. A `groups`
    that is not a list lists nothing, and an empty `group` none."""
    groups = claims.get("groups")
    return bool(group) and isinstance(groups, list) and group in groups


def verified_email(claims: dict[str, Any]) -> str:
    """The email of verified ID token `claims`, completed from UserInfo, when the IdP
    asserts it verified it, else ''.
    `email_verified` must be the boolean true (or the string "true" some IdPs
    send): a truthiness test would take the string "false" as verified.
    An address that spells another subject (`principals.account_address_refusal`: a
    grant principal, an end user's revocation key, a service account's subject, a NUL)
    is not a verified email: a sign-in stores its address as a spelling of the account's
    owner."""
    flag = claims.get("email_verified")
    if flag is True or (isinstance(flag, str) and flag.strip().lower() == "true"):
        email = str(claims.get("email") or "").strip()
        return "" if account_address_refusal(email) else email
    return ""


def personal_mode_refusal() -> str:
    """Why `oidc_jit_org_mode=personal` cannot run here ('' when it can, or is off): its
    index lives in the router's directory beside the org registry, and it lands platform
    sign-ins, which need the identity provider."""
    if settings.oidc_jit_org_mode != "personal":
        return ""
    needs = {
        "LOOM_CELL": bool(settings.cell),
        "LOOM_CELL_ROUTER_URL": bool(settings.cell_router_url),
        "LOOM_ORG_REGISTRY_REQUIRED": settings.org_registry_required,
        "LOOM_OAUTH_LOGIN_PROVIDER=oidc": settings.oauth_login_provider == "oidc",
    }
    if missing := [name for name, held in needs.items() if not held]:
        return f"oidc_jit_org_mode=personal requires {', '.join(missing)}"
    return ""


def validate_config() -> None:
    """Fail fast at boot when provider=oidc but the IdP config is incomplete, or when
    `oidc_jit_org_mode=personal` lacks what it needs."""
    if refusal := personal_mode_refusal():
        raise RuntimeError(refusal)
    if settings.oauth_login_provider != "oidc":
        return
    missing = [
        name
        for name, value in {
            # Required: loom's own stable public base URL. The IdP callback /
            # redirect_uri MUST come from trusted config, not the request Host
            # header — otherwise a spoofed Host could send an attacker-domain
            # callback to the IdP.
            "LOOM_OAUTH_ISSUER": settings.oauth_issuer,
            "LOOM_OIDC_ISSUER": settings.oidc_issuer,
            "LOOM_OIDC_CLIENT_ID": settings.oidc_client_id,
            "LOOM_OIDC_CLIENT_SECRET": settings.oidc_client_secret,
        }.items()
        if not value
    ]
    if missing:
        raise RuntimeError(f"oauth_login_provider='oidc' requires {', '.join(missing)}")
    # JIT provisioning under `fixed` needs a target org to create accounts in.
    fixed = settings.oidc_jit_org_mode == "fixed"
    if settings.oidc_jit_provision and not settings.oidc_jit_org and fixed:
        raise RuntimeError("oidc_jit_provision=true requires LOOM_OIDC_JIT_ORG")
