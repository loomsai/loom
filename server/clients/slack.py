"""Reads the channels a `slack` source names, through the bot token of an internal app.

The host is fixed (`SLACK_URL`) and a redirect is refused, never followed. A token is
accepted only while Slack says it holds both `REQUIRED_SCOPES` and nothing outside
`ALLOWED_SCOPES` (`auth_test`), so a public source's token can never read a private
channel or a direct message, or write. A source that reads private channels checks its
token against `PRIVATE_REQUIRED_SCOPES` and `PRIVATE_ALLOWED_SCOPES` instead: it reads
private channels and their members' emails, and still no direct message. Every request
draws its method from the upstream budget of the scope its entry point opened
(`server.clients.upstream_draw`), at Slack's published tier for the method
(`_DOCUMENTED`) unless the source declares a rate, and reports its answer:
a rate limit pauses the method on that credential for every process, for its
`Retry-After` or else Slack's advised minute.

Errors are those of `server.clients._vendor`, carrying the method and Slack's error
code, never a body: an answer can name channels, people and messages. Every channel id,
message timestamp, member id and email is checked before it is sent. Nothing retries:
the sync's next pass is the retry.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import httpx

from server.clients import upstream_draw
from server.clients._http import get_client
from server.clients._vendor import (
    CredentialRefused,
    NotFound,
    RateLimited,
    TooLarge,
    Unreachable,
    VendorError,
    json_object,
)
from server.core.capped_body import read_capped
from server.core.upstream_budget import Declared

SLACK_URL = "https://slack.com/api"
REQUIRED_SCOPES = frozenset({"channels:history", "channels:read"})
# Names for people, matching people by email, and the opt-out reaction; nothing that
# reads a private channel or a direct message, or writes.
ALLOWED_SCOPES = REQUIRED_SCOPES | {"users:read", "users:read.email", "reactions:read"}
# A private source reads the private channels the app is in, and their members' emails,
# which their copies' access lists hold.
PRIVATE_REQUIRED_SCOPES = REQUIRED_SCOPES | {
    "groups:history",
    "groups:read",
    "users:read",
    "users:read.email",
}
PRIVATE_ALLOWED_SCOPES = ALLOWED_SCOPES | {"groups:history", "groups:read"}
_MAX_BODY = 16 * 1024 * 1024  # not a setting: a 999-message page is well under 4 MiB
_MAX_RETRY_AFTER_S = 3600  # not a setting: the longest wait a sync turn honours
_DEFAULT_RETRY_AFTER_S = 60  # not a setting: Slack's own advice without a header
# not a setting: the upstream's published method tiers, in requests a second (Tier 2: 20 a
# minute, Tier 3: 50 a minute, Tier 4: 100 a minute), one at a time.
_DOCUMENTED: Mapping[str, Declared] = MappingProxyType(
    {
        "conversations.info": Declared(50 / 60, burst=1),
        "conversations.history": Declared(50 / 60, burst=1),
        "conversations.members": Declared(100 / 60, burst=1),
        "conversations.replies": Declared(50 / 60, burst=1),
        "users.conversations": Declared(50 / 60, burst=1),
        "users.info": Declared(100 / 60, burst=1),
        "users.list": Declared(20 / 60, burst=1),
        "users.lookupByEmail": Declared(50 / 60, burst=1),
    }
)
# Every method this client sends, each the method class it draws its budget as.
METHOD_CLASSES = frozenset(_DOCUMENTED) | {"auth.test"}
# A page asks for the most Slack hands out when the caller names no limit.
_PAGE_MAX = {"conversations.history": 999, "conversations.replies": 1000}
_MEMBERS_PAGE = 1000  # not a setting: the most conversations.members hands out a page
_USERS_PAGE = 1000  # not a setting: the most users.list hands out a page
_TOKEN_RE = re.compile(r"xoxb-[A-Za-z0-9-]{10,250}")
# A channel's id, public or private: the same pattern as `server.knowledge.domain.sources`'s
# PRIVATE_CHANNEL_ID_RE, which a client may not import. A direct (D…) conversation never
# matches; which channels a source may read is the domain's rule and the token's scopes.
CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]{6,20}")
_TS_RE = re.compile(r"\d{9,11}\.\d{6}")
_USER_RE = re.compile(r"[UWB][A-Z0-9]{6,20}")
_TEAM_RE = re.compile(r"T[A-Z0-9]{6,20}")
_WORKSPACE_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.slack\.com/")
# A Slack handle, the form `/invite @<handle>` takes.
_HANDLE_RE = re.compile(r"[a-z0-9._-]{1,80}")
_EMAIL_RE = re.compile(r"[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{1,63}")
_MAX_NAME = 80  # not a setting: a display name is shown on one line

# Slack's `error` words for a token it refuses outright.
_REFUSED_TOKEN = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "no_permission",
        "team_access_not_granted",
        "org_login_required",
        "not_allowed_token_type",
        "ekm_access_denied",
    }
)
_PASSING = frozenset({"fatal_error", "internal_error", "service_unavailable", "request_timeout"})


class TokenRefused(CredentialRefused):
    """A token Loom does not accept. `reason`: not_a_bot_token, rotating_token,
    scopes_unknown, scope_missing, scope_refused, org_install or refused; `scope` names
    the scope of scope_missing and scope_refused, and `code` Slack's error word of a
    refused one ('' for every other reason)."""

    def __init__(
        self, message: str, *, reason: str, scope: str = "", status: int = 0, code: str = ""
    ) -> None:
        super().__init__(message, status=status)
        self.reason = reason
        self.scope = scope
        self.code = code


class MissingScope(CredentialRefused):
    """Slack's `missing_scope`: the token lacks `needed` for this request."""

    def __init__(self, message: str, *, needed: str) -> None:
        super().__init__(message, status=200)
        self.needed = needed


class Throttled(RateLimited):
    """A 429 or `ratelimited`, or a request the upstream budget refused, with the
    seconds to wait."""

    def __init__(self, message: str, *, retry_after_s: int) -> None:
        super().__init__(message, status=429)
        self.retry_after_s = retry_after_s


class ThreadNotFound(NotFound):
    pass


class ChannelNotFound(NotFound):
    pass


class NotInChannel(VendorError):
    pass


@dataclass(frozen=True, slots=True)
class SlackAuth:
    team_id: str
    # https://<workspace>.slack.com/, the start of every permalink.
    url: str
    scopes: frozenset[str]
    bot_id: str = ""
    # The app's bot user, as `/invite @<bot_name>` names it; '' when Slack's answer is no
    # handle.
    bot_name: str = ""


@dataclass(frozen=True, slots=True)
class ChannelInfo:
    id: str
    name: str
    is_private: bool
    # Shared with another organisation, or offered to one.
    is_external: bool
    is_archived: bool
    is_member: bool
    # A group direct message, which Slack lists as a private conversation.
    is_mpim: bool = False


@dataclass(frozen=True, slots=True)
class Page:
    messages: list[dict[str, Any]]
    # '' at the end.
    next_cursor: str


@dataclass(frozen=True, slots=True)
class SlackUser:
    id: str
    # The display name, else the real name, else the handle.
    name: str
    # '' without users:read.email.
    email: str
    is_bot: bool
    deleted: bool
    # Whether Slack says the member confirmed `email`.
    email_confirmed: bool = False
    # An app's user, which is no person.
    is_app_user: bool = False


def parse_credential(credential: str) -> str:
    """The bot token a credential holds: the token itself, or a JSON object whose one key
    is `bot_token`. TokenRefused for anything else."""
    text = credential.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict) or set(data) != {"bot_token"}:
            raise _not_a_bot_token()
        text = data["bot_token"].strip() if isinstance(data["bot_token"], str) else ""
    if text.startswith("xoxe."):
        raise TokenRefused(
            "token rotation is on for this app: turn it off, reinstall the app and use its "
            "new xoxb- token",
            reason="rotating_token",
        )
    if not _TOKEN_RE.fullmatch(text):
        raise _not_a_bot_token()
    return text


def _not_a_bot_token() -> TokenRefused:
    return TokenRefused(
        "the credential is not a bot token: give the app's xoxb- token", reason="not_a_bot_token"
    )


async def auth_test(token: str, *, private: bool = False) -> SlackAuth:
    """The token's workspace, scopes and bot user. TokenRefused when Slack does not say
    which scopes it holds, when it lacks a required one or holds one Loom does not
    allow, and for an app installed for a whole Enterprise org. `private` checks the
    scopes of a source that reads private channels."""
    required = PRIVATE_REQUIRED_SCOPES if private else REQUIRED_SCOPES
    allowed = PRIVATE_ALLOWED_SCOPES if private else ALLOWED_SCOPES
    body, headers = await _call(token, "auth.test", {})
    raw = headers.get("x-oauth-scopes")
    if raw is None:
        raise TokenRefused(
            "Slack did not say which scopes the token holds, so Loom cannot check them",
            reason="scopes_unknown",
        )
    scopes = frozenset(s.strip() for s in raw.split(",") if s.strip())
    if missing := sorted(required - scopes):
        raise TokenRefused(
            f"the token lacks {missing[0]}; add it to the app and reinstall it",
            reason="scope_missing",
            scope=missing[0],
        )
    if extra := sorted(scopes - allowed):
        raise TokenRefused(
            f"the token holds {extra[0]}, which Loom does not allow; create a token without it",
            reason="scope_refused",
            scope=extra[0],
        )
    if body.get("is_enterprise_install") is True:
        raise TokenRefused(
            "the app is installed for a whole Enterprise org; install it in one workspace",
            reason="org_install",
        )
    team_id, url = str(body.get("team_id") or ""), str(body.get("url") or "")
    if not _TEAM_RE.fullmatch(team_id) or not _WORKSPACE_URL_RE.fullmatch(url):
        raise VendorError("auth.test: unexpected answer")
    user = str(body.get("user") or "")
    return SlackAuth(
        team_id=team_id,
        url=url,
        scopes=scopes,
        bot_id=str(body.get("bot_id") or ""),
        bot_name=user if _HANDLE_RE.fullmatch(user) else "",
    )


async def channel_info(token: str, channel: str) -> ChannelInfo:
    """One channel's name and state. ValueError before any request for an id that is no
    channel's."""
    _checked(CHANNEL_ID_RE, channel, "channel")
    body, _ = await _call(token, "conversations.info", {"channel": channel})
    raw = body.get("channel")
    if not isinstance(raw, dict):
        raise VendorError("conversations.info: unexpected answer")
    return _channel(raw, member=bool(raw.get("is_member")))


async def app_channels(
    token: str, *, cursor: str = "", private: bool = False
) -> tuple[list[ChannelInfo], str]:
    """One page of the public channels the app is in (the private ones with `private`),
    archived ones included, and the cursor of the next page ('' at the end)."""
    params: dict[str, Any] = {
        "types": "private_channel" if private else "public_channel",
        "exclude_archived": "false",
        "limit": 1000,
    }
    if cursor:
        params["cursor"] = cursor
    body, _ = await _call(token, "users.conversations", params)
    found = [_channel(c, member=True) for c in body.get("channels") or [] if isinstance(c, dict)]
    return found, _next_cursor("users.conversations", body, cursor)


async def channel_members(token: str, channel: str, *, cursor: str = "") -> tuple[list[str], str]:
    """One page of a channel's member ids, and the cursor of the next page ('' at the
    end). A value that is no member id is left out."""
    _checked(CHANNEL_ID_RE, channel, "channel")
    params: dict[str, Any] = {"channel": channel, "limit": _MEMBERS_PAGE}
    if cursor:
        params["cursor"] = cursor
    body, _ = await _call(token, "conversations.members", params)
    raw = body.get("members")
    if not isinstance(raw, list):
        raise VendorError("conversations.members: unexpected answer")
    found = [m for m in raw if isinstance(m, str) and _USER_RE.fullmatch(m)]
    return found, _next_cursor("conversations.members", body, cursor)


async def history(
    token: str,
    channel: str,
    *,
    oldest: str,
    cursor: str = "",
    latest: str = "",
    inclusive: bool = False,
    limit: int = 0,
) -> Page:
    """One page of a channel's messages from `oldest` (to `latest` when given), newest
    first; `inclusive` counts both bounds and is sent only with both. `limit` 0 asks for
    the most a page holds."""
    _checked(CHANNEL_ID_RE, channel, "channel")
    _checked(_TS_RE, oldest, "oldest")
    params: dict[str, Any] = {"channel": channel, "oldest": oldest}
    if latest:
        _checked(_TS_RE, latest, "latest")
        params["latest"] = latest
        if inclusive:
            params["inclusive"] = "true"
    return await _page(token, "conversations.history", params, cursor, limit)


async def replies(token: str, channel: str, ts: str, *, cursor: str = "", limit: int = 0) -> Page:
    """One page of a thread: its parent, then its replies, oldest first."""
    _checked(CHANNEL_ID_RE, channel, "channel")
    _checked(_TS_RE, ts, "ts")
    params: dict[str, Any] = {"channel": channel, "ts": ts}
    return await _page(token, "conversations.replies", params, cursor, limit)


async def user_info(token: str, user: str) -> SlackUser:
    """A member's name, and email when the token holds users:read.email."""
    _checked(_USER_RE, user, "user")
    body, _ = await _call(token, "users.info", {"user": user})
    raw = body.get("user")
    if not isinstance(raw, dict):
        raise VendorError("users.info: unexpected answer")
    return _user(raw, user)


async def workspace_members(token: str, *, cursor: str = "") -> tuple[list[SlackUser], str]:
    """One page of the workspace's member directory, bots and deactivated members
    included, and the cursor of the next page ('' at the end). An entry that names no
    member id is left out."""
    params: dict[str, Any] = {"limit": _USERS_PAGE}
    if cursor:
        params["cursor"] = cursor
    body, _ = await _call(token, "users.list", params)
    raw = body.get("members")
    if not isinstance(raw, list):
        raise VendorError("users.list: unexpected answer")
    found = [
        _user(m, "")
        for m in raw
        if isinstance(m, dict) and _USER_RE.fullmatch(str(m.get("id") or ""))
    ]
    return found, _next_cursor("users.list", body, cursor)


def _user(raw: dict[str, Any], user: str) -> SlackUser:
    """A member as `users.info` and `users.list` answer one; `user` is its id when the
    answer names none."""
    found = raw.get("profile")
    profile: dict[str, Any] = found if isinstance(found, dict) else {}
    names = (
        profile.get("display_name_normalized"),
        profile.get("display_name"),
        raw.get("real_name"),
        raw.get("name"),
    )
    name = next((" ".join(str(n).split()) for n in names if str(n or "").strip()), "")
    return SlackUser(
        id=str(raw.get("id") or user),
        name=name[:_MAX_NAME],
        email=str(profile.get("email") or "").strip().lower(),
        is_bot=bool(raw.get("is_bot")),
        deleted=bool(raw.get("deleted")),
        email_confirmed=raw.get("is_email_confirmed") is True,
        is_app_user=bool(raw.get("is_app_user")),
    )


async def lookup_by_email(token: str, email: str) -> str | None:
    """The member id of the workspace member with `email`, None when there is none.
    ValueError before any request for a value that is no address; MissingScope without
    users:read.email."""
    address = email.strip().lower()
    _checked(_EMAIL_RE, address, "email")
    try:
        body, _ = await _call(token, "users.lookupByEmail", {"email": address})
    except NotFound:
        return None
    raw = body.get("user")
    found = str(raw.get("id") or "") if isinstance(raw, dict) else ""
    return found if _USER_RE.fullmatch(found) else None


def _checked(pattern: re.Pattern[str], value: str, what: str) -> None:
    if not pattern.fullmatch(value):
        raise ValueError(f"{what}: not a value Slack takes")


def _channel(raw: dict[str, Any], *, member: bool) -> ChannelInfo:
    return ChannelInfo(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        is_private=bool(raw.get("is_private")),
        is_external=bool(raw.get("is_ext_shared") or raw.get("is_pending_ext_shared")),
        is_archived=bool(raw.get("is_archived")),
        is_member=member,
        is_mpim=bool(raw.get("is_mpim")),
    )


async def _page(token: str, method: str, params: dict[str, Any], cursor: str, limit: int) -> Page:
    params["limit"] = limit or _PAGE_MAX[method]
    if cursor:
        params["cursor"] = cursor
    body, _ = await _call(token, method, params)
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    return Page(messages=messages, next_cursor=_next_cursor(method, body, cursor))


def _next_cursor(method: str, body: dict[str, Any], cursor: str) -> str:
    """The answer's next cursor; a cursor that names the page just read would loop."""
    meta = body.get("response_metadata")
    found = str(meta.get("next_cursor") or "") if isinstance(meta, dict) else ""
    if found and found == cursor:
        raise VendorError(f"{method}: invalid_cursor", status=400)
    return found


def _retry_after(headers: httpx.Headers) -> int:
    try:
        seconds = int(headers.get("retry-after") or "")
    except ValueError:
        return _DEFAULT_RETRY_AFTER_S
    return min(max(seconds, 1), _MAX_RETRY_AFTER_S)


async def _call(
    token: str, method: str, params: dict[str, Any]
) -> tuple[dict[str, Any], httpx.Headers]:
    """One GET of `method`, drawn from the budget as its own method class, and its `ok`
    answer with the answer's headers."""
    documented = _DOCUMENTED.get(method)
    try:
        await upstream_draw.draw(method, documented=documented)
    except upstream_draw.BudgetDenied as e:
        wait = max(1, math.ceil(e.retry_after_s))
        raise Throttled(f"{method}: rate_limited", retry_after_s=wait) from e
    try:
        async with get_client().stream(
            "GET",
            f"{SLACK_URL}/{method}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        ) as resp:
            body = await read_capped(resp, _MAX_BODY)
            status, headers = resp.status_code, resp.headers
    except httpx.RequestError as e:
        raise Unreachable(f"{method}: {type(e).__name__}") from None
    answer = json_object(body, method) if 200 <= status < 300 and body is not None else {}
    if status == 429 or answer.get("error") == "ratelimited":
        # Slack answers a rate limit inside a 200 body too, and advises a minute when it
        # names no wait: the budget learns either as a 429 that pauses the method as long.
        wait = _retry_after(headers)
        seen = httpx.Headers(headers)
        seen["retry-after"] = str(wait)
        await upstream_draw.observed(429, seen, method, documented=documented)
        raise Throttled(f"{method}: rate_limited", retry_after_s=wait)
    await upstream_draw.observed(status, headers, method, documented=documented)
    if 300 <= status < 400:
        raise VendorError(f"{method}: redirected", status=status)
    if status in (401, 403):
        raise CredentialRefused(f"{method}: http_{status}", status=status)
    if status >= 400:
        raise VendorError(f"{method}: http_{status}", status=status)
    if body is None:
        raise TooLarge(f"{method}: over {_MAX_BODY} bytes")
    if answer.get("ok") is True:
        return answer, headers
    raise _error(method, answer)


def _error(method: str, body: dict[str, Any]) -> VendorError:
    """The error a refused answer (`ok: false`) stands for, named by Slack's code."""
    error = str(body.get("error") or "")
    if error in _REFUSED_TOKEN:
        return TokenRefused(f"{method}: {error}", reason="refused", status=200, code=error)
    if error == "missing_scope":
        return MissingScope(f"{method}: missing_scope", needed=str(body.get("needed") or ""))
    if error == "channel_not_found":
        return ChannelNotFound(f"{method}: channel_not_found", status=404)
    if error == "thread_not_found":
        return ThreadNotFound(f"{method}: thread_not_found", status=404)
    if error == "not_in_channel":
        return NotInChannel(f"{method}: not_in_channel", status=403)
    if error in ("user_not_found", "users_not_found"):
        return NotFound(f"{method}: {error}", status=404)
    if error in _PASSING:
        return VendorError(f"{method}: {error}", status=503)
    return VendorError(f"{method}: {error[:40]}", status=400)


__all__ = [
    "ALLOWED_SCOPES",
    "CHANNEL_ID_RE",
    "METHOD_CLASSES",
    "PRIVATE_ALLOWED_SCOPES",
    "PRIVATE_REQUIRED_SCOPES",
    "REQUIRED_SCOPES",
    "SLACK_URL",
    "ChannelInfo",
    "ChannelNotFound",
    "CredentialRefused",
    "MissingScope",
    "NotFound",
    "NotInChannel",
    "Page",
    "RateLimited",
    "SlackAuth",
    "SlackUser",
    "ThreadNotFound",
    "Throttled",
    "TokenRefused",
    "TooLarge",
    "Unreachable",
    "VendorError",
    "app_channels",
    "auth_test",
    "channel_info",
    "channel_members",
    "history",
    "lookup_by_email",
    "parse_credential",
    "replies",
    "user_info",
    "workspace_members",
]
