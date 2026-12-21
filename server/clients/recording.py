"""Zoom transcripts for a `recording` source, never audio or video.

The credential is a server-to-server app's JSON (account_id, client_id and
client_secret), exchanged with the account-credentials grant. Ended meeting
instances are listed, each instance's TRANSCRIPT WebVTT files are downloaded, and its
past participants are read when the token holds a participants scope.

Tokens must report read-only scopes. API hosts are fixed, and transcript downloads
go only to the store's HTTPS hosts. A recording's share link is kept as its path on a
store host, never its query or fragment, where the passcode travels. Errors are shared
with server.clients._vendor.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

from server.clients._http import get_client
from server.clients._vendor import (
    CredentialRefused,
    NotFound,
    RateLimited,
    Redirected,
    TooLarge,
    VendorError,
    bearer_get,
    exchange_token,
    get_capped,
)

_ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
_ZOOM_URL = "https://api.zoom.us/v2"
# A meeting instance's uuid (base64 with `+`, `/` and `=`).
_UUID_RE = re.compile(r"[A-Za-z0-9+/=_-]{1,128}")
# Scopes that read past-meeting participants, granular and classic.
PARTICIPANT_SCOPES = frozenset(
    {
        "meeting:read:list_past_participants:admin",
        "meeting:read:list_past_participants",
        "meeting:read:admin",
        "meeting:read",
    }
)
# The participants scope docs and messages name.
PARTICIPANTS_SCOPE_NAMED = "meeting:read:list_past_participants:admin"
MAX_PARTICIPANTS = 1000  # not a setting: bounds the pages one instance's read takes
_PARTICIPANTS_PAGE = 300  # not a setting: the store's largest page


@dataclass(frozen=True)
class ZoomToken:
    """An access token and the scopes the store granted it."""

    # Kept out of repr, so a logged or raised token never shows.
    token: str = field(repr=False)
    scopes: frozenset[str] = frozenset()


def _credential(credential: str, fields: tuple[str, ...], what: str) -> dict[str, str]:
    """The string `fields` of a JSON credential; CredentialRefused when one is missing."""
    try:
        data = json.loads(credential)
    except ValueError:
        raise CredentialRefused(f"the credential is not {what}") from None
    if not isinstance(data, dict):
        raise CredentialRefused(f"the credential is not {what}")
    values = {f: data.get(f) for f in fields}
    if not all(isinstance(v, str) and v for v in values.values()):
        raise CredentialRefused(f"the credential is not {what}: it needs {', '.join(fields)}")
    return {f: str(v) for f, v in values.items()}


def _read_only_zoom(scopes: list[str]) -> bool:
    """Every scope reads: `<resource>:read[:<detail>...]`."""
    return bool(scopes) and all(s.split(":")[1:2] == ["read"] for s in scopes)


async def _token(
    url: str, what: str, read_only: Callable[[list[str]], bool], **kw: Any
) -> tuple[str, frozenset[str]]:
    """The access token and its scopes."""
    answer = await exchange_token(get_client(), url, what, **kw)
    # Fail closed: a credential that can change the store, or that does not say what
    # it can do, is refused, so a stored credential never holds more than reads.
    scope = answer.get("scope")
    if not isinstance(scope, str) or not read_only(scope.split()):
        raise CredentialRefused(f"{what}: the credential grants more than read-only scopes")
    return str(answer["access_token"]), frozenset(scope.split())


async def zoom_token(credential: str) -> ZoomToken:
    """An access token from a server-to-server app's credential, with its scopes."""
    fields = _credential(
        credential, ("account_id", "client_id", "client_secret"), "a server-to-server app's JSON"
    )
    basic = base64.b64encode(f"{fields['client_id']}:{fields['client_secret']}".encode()).decode()
    token, scopes = await _token(
        _ZOOM_TOKEN_URL,
        "token exchange",
        _read_only_zoom,
        data={"grant_type": "account_credentials", "account_id": fields["account_id"]},
        headers={"Authorization": f"Basic {basic}"},
    )
    return ZoomToken(token, scopes)


async def zoom_instances(token: str, meeting_id: str) -> list[dict[str, Any]]:
    """A meeting's ended instances (`uuid`, `start_time`); NotFound when the account
    has no such meeting. `meeting_id` was checked by the caller (`parse_config`,
    `sources.meeting_id_of`)."""
    data = await bearer_get(
        get_client(),
        f"{_ZOOM_URL}/past_meetings/{meeting_id}/instances",
        token,
        f"meeting {meeting_id}",
    )
    return [m for m in data.get("meetings") or [] if isinstance(m, dict)]


def valid_uuid(uuid: str) -> bool:
    return bool(_UUID_RE.fullmatch(uuid))


def uuid_path(uuid: str) -> str:
    """An instance's uuid as a path segment: encoded twice when it starts with `/` or
    holds `//`, as the store asks, once otherwise."""
    if not valid_uuid(uuid):
        raise ValueError("not a meeting instance uuid")
    once = quote(uuid, safe="")
    return quote(once, safe="") if uuid.startswith("/") or "//" in uuid else once


async def zoom_recording(token: str, uuid: str) -> dict[str, Any] | None:
    """One meeting instance's recording (`share_url`, `recording_files`), or None
    when the instance was not recorded."""
    try:
        return await bearer_get(
            get_client(), f"{_ZOOM_URL}/meetings/{uuid_path(uuid)}/recordings", token, "recording"
        )
    except NotFound:
        return None


async def recording_state(token: str, uuid: str) -> str:
    """`present` (a completed transcript file), `no_transcript`, or `not_found` (the store
    answered 404). Every other answer raises (RateLimited, CredentialRefused, VendorError)."""
    found = await zoom_recording(token, uuid)
    if found is None:
        return "not_found"
    files = [f for f in found.get("recording_files") or [] if isinstance(f, dict)]
    if any(
        f.get("file_type") == "TRANSCRIPT" and f.get("status", "completed") == "completed"
        for f in files
    ):
        return "present"
    return "no_transcript"


async def zoom_participants(token: str, uuid: str) -> list[dict[str, Any]]:
    """An ended instance's participants (`name`, `user_email`, `id`), page by page up to
    MAX_PARTICIPANTS; NotFound for an instance past the store's report window or a plan
    without the report. ValueError for an invalid uuid, before any request. A page that
    names no one ends the read, and so does the page bound, whatever the next-page token
    says."""
    url = f"{_ZOOM_URL}/past_meetings/{uuid_path(uuid)}/participants"
    found: list[dict[str, Any]] = []
    params: dict[str, Any] = {"page_size": _PARTICIPANTS_PAGE}
    # The full pages MAX_PARTICIPANTS takes, and one more for a page the store cut short.
    for _ in range(-(-MAX_PARTICIPANTS // _PARTICIPANTS_PAGE) + 1):
        data = await bearer_get(get_client(), url, token, "participants", params=params)
        rows = [p for p in data.get("participants") or [] if isinstance(p, dict)]
        found += rows
        page = str(data.get("next_page_token") or "")
        if not rows or not page or len(found) >= MAX_PARTICIPANTS:
            break
        params["next_page_token"] = page
    return found[:MAX_PARTICIPANTS]


def zoom_share_link(url: str) -> str:
    """A recording's share link as Loom keeps it: https on the store's host, its path
    alone (no query or fragment, so no passcode); '' for any other link."""
    if not zoom_download_allowed(url):
        return ""
    parts = urlsplit(url)
    if parts.path.strip("/") == "":
        return ""
    return f"https://{(parts.hostname or '').lower()}{parts.path}"


def zoom_download_allowed(url: str) -> bool:
    """Whether a transcript's download link is on the store's own https hosts, the
    only place its token may go."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "zoom.us" or host.endswith(".zoom.us"))


async def zoom_download(token: str, url: str, *, max_bytes: int) -> str:
    """A transcript file's text, read up to `max_bytes`; TooLarge past it. A link that
    answers a redirect to another of the store's hosts is read there once, without the
    token; a redirect off the store's hosts, and a second one to another address, is
    the VendorError."""
    if not zoom_download_allowed(url):
        raise ValueError("not a download link of the store")
    what = "transcript download"
    try:
        body = await get_capped(get_client(), url, token, what, max_bytes=max_bytes)
    except Redirected as moved:
        if not zoom_download_allowed(moved.location):
            raise
        body = await get_capped(get_client(), moved.location, None, what, max_bytes=max_bytes)
    return body.decode("utf-8", errors="replace")


__all__ = [
    "MAX_PARTICIPANTS",
    "PARTICIPANTS_SCOPE_NAMED",
    "PARTICIPANT_SCOPES",
    "CredentialRefused",
    "NotFound",
    "RateLimited",
    "TooLarge",
    "VendorError",
    "ZoomToken",
    "recording_state",
    "uuid_path",
    "valid_uuid",
    "zoom_download",
    "zoom_download_allowed",
    "zoom_instances",
    "zoom_participants",
    "zoom_recording",
    "zoom_share_link",
    "zoom_token",
]
