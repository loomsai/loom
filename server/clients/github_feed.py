"""Bounded API calls for a team's tracker feed: reads, and the POST that mints its token."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
import jwt

from server.clients._http import get_client
from server.clients.github import _headers
from server.core.capped_body import read_capped
from server.core.github_values import (
    PAGE_SIZE,
    FeedInputError,
    positive_id,
    repository,
    since_parameter,
)

API = "https://api.github.com"
PAGE_MAX_BYTES = 4 * 1024 * 1024  # not a setting: fixed memory ceiling for one CLI response
SCAN_MAX_BYTES = 24 * 1024 * 1024  # not a setting: fixed memory ceiling for one CLI scan
STREAMS = {"items": "issues", "comments": "issues/comments", "review_comments": "pulls/comments"}
# The issue time is a minute back, for a clock that runs ahead of the API's.
# not a setting: the API refuses an assertion that lasts over ten minutes
ASSERTION_TTL_S = 540


class FeedProviderError(RuntimeError):
    """A provider response failed without exposing its content."""


class FeedTokenRefused(FeedProviderError):
    """The provider refused the credential itself: a 401 from GitHub (the token expired
    or was revoked), or an API key Linear refuses."""


@dataclass(frozen=True)
class Batch:
    items: list[dict[str, Any]]
    complete: bool


@dataclass(frozen=True)
class Application:
    """What mints an installation token. It lives in memory, for one run."""

    app_id: str
    installation_id: int
    key: str = field(repr=False)


async def _call(
    method: str,
    path: str,
    token: str,
    *,
    ok: int = 200,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[Any, int]:
    try:
        # not a setting: fixed per-request ceiling inside the operator CLI turn
        async with asyncio.timeout(15):
            async with get_client().stream(
                method,
                API + path,
                headers=_headers(token),
                params=params,
                json=body,
                follow_redirects=False,
            ) as response:
                if response.status_code != ok:
                    refused = response.status_code == 401
                    raise (FeedTokenRefused if refused else FeedProviderError)(
                        f"GitHub feed http_{response.status_code}"
                    )
                answer = await read_capped(response, PAGE_MAX_BYTES)
        if answer is None:
            raise FeedProviderError("GitHub feed response exceeds the size bound")
        return json.loads(answer), len(answer)
    except (httpx.RequestError, TimeoutError, ValueError) as exc:
        raise FeedProviderError(f"GitHub feed {type(exc).__name__}") from None


async def _get(path: str, token: str, params: dict[str, Any] | None = None) -> tuple[Any, int]:
    return await _call("GET", path, token, params=params)


async def installation_token(application: Application, repo: str) -> str:
    """A token for `repo` alone, minted from the application's key. A token that could
    write is refused, so the key an operator mounts is a read-only application's."""
    name = repository(repo).split("/")[1]
    installation = positive_id(application.installation_id)
    issued = int(time.time()) - 60
    claims = {"iss": application.app_id, "iat": issued, "exp": issued + 60 + ASSERTION_TTL_S}
    try:
        assertion = jwt.encode(claims, application.key, algorithm="RS256")
    except Exception:  # noqa: BLE001 — the refusal is fixed text: the library's may describe the key
        raise FeedInputError("application key cannot sign an assertion") from None
    data, _ = await _call(
        "POST",
        f"/app/installations/{installation}/access_tokens",
        assertion,
        ok=201,
        body={"repositories": [name]},
    )
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise FeedProviderError("GitHub feed expected an installation token")
    permissions = data.get("permissions")
    # No stated permission is as unverifiable as a write among them.
    if (
        not isinstance(permissions, dict)
        or not permissions
        or any(level != "read" for level in permissions.values())
    ):
        raise FeedInputError("installation token is not read-only; use a read-only application")
    return token


async def metadata(repo: str, token: str) -> dict[str, Any]:
    data, _ = await _get(f"/repos/{repository(repo)}", token)
    if not isinstance(data, dict):
        raise FeedProviderError("GitHub feed expected repository metadata")
    return data


async def pull_request(repo: str, token: str, number: int) -> dict[str, Any]:
    number = positive_id(number)
    data, _ = await _get(f"/repos/{repository(repo)}/pulls/{number}", token)
    if not isinstance(data, dict) or data.get("number") != number:
        raise FeedProviderError("GitHub feed mismatched pull request")
    return data


async def pages(
    repo: str, token: str, stream: str, since: datetime | None, *, max_pages: int
) -> Batch:
    if stream not in STREAMS or not 2 <= max_pages <= 100:
        raise FeedProviderError("GitHub feed requires a known stream and 2..100 max-pages")
    path = f"/repos/{repository(repo)}/{STREAMS[stream]}"
    params: dict[str, Any] = dict(sort="updated", direction="asc", per_page=PAGE_SIZE)
    if stream == "items":
        params["state"] = "all"
    if since is not None:
        params["since"] = since_parameter(since)
    out: list[dict[str, Any]] = []
    size = 0
    for page in range(1, max_pages + 1):
        data, count = await _get(path, token, {**params, "page": page})
        size += count
        if size > SCAN_MAX_BYTES:
            raise FeedProviderError("GitHub feed scan exceeds the size bound")
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise FeedProviderError("GitHub feed expected an object list")
        if len(data) > PAGE_SIZE:
            raise FeedProviderError("GitHub feed page exceeds its item bound")
        out.extend(data)
        if len(data) < PAGE_SIZE:
            return Batch(out, complete=True)
        if page < max_pages:
            await asyncio.sleep(0.7)
    return Batch(out, complete=False)
