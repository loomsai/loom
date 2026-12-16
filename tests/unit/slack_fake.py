"""A Slack Web API held in process memory, for unit tests of `server.clients.slack` and
the `slack` source: `FakeSlack.install(monkeypatch)` answers every request the client
sends through an `httpx.MockTransport`, records each one, and runs the client's pacing
and hold-back on a clock the test moves (`now`, `slept`).

A channel is public, unshared and holds the app unless `channel(...)` says otherwise; a
private one answers `missing_scope` (`groups:read`), as Slack does for a token without a
private-channel scope. `queue(method, response)` answers the next request of `method`
with `response` instead.

A channel's history is `messages[channel]` (top-level messages and thread parents, any
order) and a thread's parent and replies `threads[(channel, ts)]`: history and replies
answer them in Slack's order and page them `page_size_history` at a time, and a ts with
neither is `thread_not_found`. `users[member]` answers users.info."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from server.clients import slack

TOKEN = "xoxb-test-fake-bot-token-one"
OTHER_TOKEN = "xoxb-test-fake-bot-token-two"
TEAM = "T0123ABCD"
SCOPES = "channels:history,channels:read,users:read,users:read.email"


@dataclass
class FakeSlack:
    scopes: str | None = SCOPES
    team: str = TEAM
    user: str = "loom"
    enterprise: bool = False
    # Per token, the scopes and team auth.test answers, when they differ from the above.
    tokens: dict[str, tuple[str, str]] = field(default_factory=dict)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    answers: dict[str, list[httpx.Response]] = field(default_factory=dict)
    # users.conversations: channels a page holds.
    page_size: int = 1000
    messages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    threads: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    # conversations.history and conversations.replies: messages a page holds.
    page_size_history: int = 999
    now: float = 1000.0
    slept: list[float] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeSlack:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        monkeypatch.setattr(slack, "get_client", lambda: client)
        monkeypatch.setattr(slack, "_clock", lambda: self.now)
        monkeypatch.setattr(slack, "_sleep", self._sleep)
        monkeypatch.setattr(slack, "_NEXT_AT", {})
        monkeypatch.setattr(slack, "_NOT_BEFORE", {})
        return self

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def channel(
        self,
        cid: str,
        name: str,
        *,
        member: bool = True,
        private: bool = False,
        archived: bool = False,
        external: bool = False,
    ) -> None:
        self.channels[cid] = {
            "id": cid,
            "name": name,
            "is_member": member,
            "is_private": private,
            "is_archived": archived,
            "is_ext_shared": external,
        }

    def queue(self, method: str, response: httpx.Response) -> None:
        self.answers.setdefault(method, []).append(response)

    def methods(self) -> list[str]:
        """The method of each request, in order."""
        return [r.url.path.removeprefix("/api/") for r in self.requests]

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method = request.url.path.removeprefix("/api/")
        if self.answers.get(method):
            return self.answers[method].pop(0)
        params = request.url.params
        if method == "auth.test":
            return self._auth(request)
        if method == "conversations.info":
            return self._info(params["channel"])
        if method == "users.conversations":
            return self._app_channels(params.get("cursor", ""))
        if method == "conversations.history":
            found = self.channels.get(params["channel"])
            if found is None:
                return _refused("channel_not_found")
            if found["is_private"]:
                return _refused("missing_scope", needed="groups:history")
            return self._history(params)
        if method == "conversations.replies":
            return self._replies(params)
        if method == "users.info":
            user = self.users.get(params["user"])
            if user is None:
                return _refused("user_not_found")
            return httpx.Response(200, json={"ok": True, "user": user})
        return _refused("unknown_method")

    def _history(self, params: httpx.QueryParams) -> httpx.Response:
        inclusive = params.get("inclusive") == "true"
        low, high = _key(params["oldest"]), _key(params.get("latest") or "9999999999.999999")
        held = [
            m
            for m in self.messages.get(params["channel"], [])
            if (low <= _key(m["ts"]) if inclusive else low < _key(m["ts"]))
            and (_key(m["ts"]) <= high if inclusive else _key(m["ts"]) < high)
        ]
        held.sort(key=lambda m: _key(m["ts"]), reverse=True)
        return self._paged(held, params)

    def _replies(self, params: httpx.QueryParams) -> httpx.Response:
        found = self.threads.get((params["channel"], params["ts"]))
        if found is None:
            return _refused("thread_not_found")
        return self._paged(sorted(found, key=lambda m: _key(m["ts"])), params)

    def _paged(self, held: list[dict[str, Any]], params: httpx.QueryParams) -> httpx.Response:
        size = min(int(params.get("limit") or self.page_size_history), self.page_size_history)
        start = int(params.get("cursor") or 0)
        more = start + size < len(held)
        meta = {"next_cursor": str(start + size) if more else ""}
        body = {"ok": True, "messages": held[start : start + size], "response_metadata": meta}
        return httpx.Response(200, json=body)

    def _auth(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        scopes, team = self.tokens.get(token, (self.scopes, self.team))
        body = {
            "ok": True,
            "team_id": team,
            "url": "https://acme.slack.com/",
            "user": self.user,
            "bot_id": "B0123ABCD",
            "is_enterprise_install": self.enterprise,
        }
        headers = {"x-oauth-scopes": scopes} if scopes is not None else {}
        return httpx.Response(200, json=body, headers=headers)

    def _info(self, cid: str) -> httpx.Response:
        found = self.channels.get(cid)
        if found is None:
            return _refused("channel_not_found")
        if found["is_private"]:
            return _refused("missing_scope", needed="groups:read")
        return httpx.Response(200, json={"ok": True, "channel": found})

    def _app_channels(self, cursor: str) -> httpx.Response:
        held = [c for c in self.channels.values() if c["is_member"] and not c["is_private"]]
        start = int(cursor or 0)
        page = held[start : start + self.page_size]
        more = start + self.page_size < len(held)
        meta = {"next_cursor": str(start + self.page_size) if more else ""}
        return httpx.Response(200, json={"ok": True, "channels": page, "response_metadata": meta})


def _key(ts: str) -> tuple[int, int]:
    seconds, _, micros = ts.partition(".")
    return int(seconds), int(micros or 0)


def _refused(error: str, **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": error, **extra})


def refused(error: str, **extra: Any) -> httpx.Response:
    """Slack's `ok: false` answer with `error`."""
    return _refused(error, **extra)


__all__ = ["OTHER_TOKEN", "SCOPES", "TEAM", "TOKEN", "FakeSlack", "refused"]
