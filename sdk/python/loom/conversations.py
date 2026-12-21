"""Conversations client.

Append and query message-level chat history that persists across
sessions. Your chat surface or agent code calls this to record threads;
Loom itself is not the live chat surface.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any, Literal

from loom.memory import SENTINEL
from loom.transport import replay_key

if TYPE_CHECKING:
    from loom.agent import Agent

ChatRole = Literal["user", "assistant", "system", "tool"]


def _session_field(thread_id: str | None, ref: str | None) -> dict[str, str]:
    """The body field that names the session: `thread_id`, or a search hit's `ref`.

    The server takes exactly one of them; refusing here saves the round trip."""
    if thread_id is not None and ref is None:
        return {"thread_id": thread_id}
    if ref is not None and thread_id is None:
        return {"ref": ref}
    raise ValueError(
        "pass thread_id or ref (a session:<id>#<n> from a search hit), not both or neither"
    )


def _iso(value: str | date | None) -> str | None:
    """A date or datetime as ISO text; text and None pass through as given."""
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()


class ConversationsClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    def _identity(self, agent_id: str | None = None) -> dict[str, str]:
        return {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "agent": agent_id or self._agent.agent,
        }

    async def create(
        self,
        thread_id: str,
        *,
        title: str = "",
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Open a thread container with title + metadata + run_id.

        Optional — `append()` works without `create()` (the thread comes
        into existence on first append). Use this for a stable named
        thread: a title, `run_id` binding, and thread-level metadata
        rather than per-message. `thread_id` is any text UTF-8 can encode
        and is sent in the body as given. It is also the call's idempotency
        key when a header can carry it (printable ASCII text with no space
        at either end); any other id is sent under `sha256-` and the hex
        SHA-256 of its UTF-8 bytes, so a repeat of the call sends the same
        key. A `thread_id` that is not `str`, or that UTF-8 cannot encode
        (a lone surrogate), raises the `input` `LoomError` of
        `loom.transport.replay_key` and nothing is sent.
        """
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update(
            {
                "thread_id": thread_id,
                "title": title,
                "metadata": metadata or {},
                "run_id": run_id or SENTINEL,
                "user_id": user_id or SENTINEL,
            }
        )
        key = replay_key("/v1/conversation.create", thread_id, "thread_id")
        return await self._agent.transport.post(
            "/v1/conversation.create",
            payload,
            idempotency_key=key,
        )

    async def append(
        self,
        thread_id: str,
        msg_id: str,
        role: ChatRole,
        content: str,
        *,
        reasoning: str = "",
        user_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        tokens: int = 0,
    ) -> dict[str, Any]:
        """Append one message to a thread.

        `msg_id` is caller-provided (ULID recommended) so the server can
        dedup retries on transport errors. Use `reasoning` to attach the
        model's chain-of-thought as a first-class column distinct from
        `content`. `msg_id` is any text UTF-8 can encode and is sent in the
        body as given. It is also the call's idempotency key when a header
        can carry it (printable ASCII text with no space at either end);
        any other id is sent under `sha256-` and the hex SHA-256 of its
        UTF-8 bytes, so a repeat of the call sends the same key. A `msg_id`
        that is not `str`, or that UTF-8 cannot encode (a lone surrogate),
        raises the `input` `LoomError` of `loom.transport.replay_key` and
        nothing is sent.
        """
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update(
            {
                "thread_id": thread_id,
                "msg_id": msg_id,
                "role": role,
                "content": content,
                "reasoning": reasoning,
                "user_id": user_id or SENTINEL,
                "run_id": run_id or SENTINEL,
                "metadata": metadata or {},
                "tokens": tokens,
            }
        )
        key = replay_key("/v1/conversation.append", msg_id, "msg_id")
        return await self._agent.transport.post(
            "/v1/conversation.append",
            payload,
            idempotency_key=key,
        )

    async def get(
        self,
        thread_id: str | None = None,
        *,
        ref: str | None = None,
        window: int = 3,
        max_chars: int = 2000,
        include_messages: bool = False,
        limit: int = 100,
        offset: int = 0,
        order: Literal["asc", "desc"] = "asc",
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch one thread by id, or the turns around a search hit's `ref`.

        Pass exactly one of `thread_id` and `ref`.

        A thread read returns the thread row and a message count;
        `include_messages=True` also returns a slice of messages for replay.
        `order="asc"` (default) pages oldest-first; `order="desc"` pages
        from the tail — `limit=N, offset=0` is the newest N turns, newest
        first. Returns `{found, thread_id, title, metadata, run_id, user_id,
        agent, created_at, updated_at, msg_count, messages: [...],
        next_cursor, deletable}`.

        A `ref` read (`session:<id>#<n>`, as a `search` hit gives it)
        returns the hit's turn and up to `window` turns on each side of it
        (0-20), every agent's, each cut to `max_chars` characters (40-8000)
        and marked `truncated` when cut. The session is looked up in this
        namespace, then in the caller's other namespaces, and read from its
        recorded conversation or, when it has none, from the turns kept for
        memory extraction (`source` says which). Returns `{found, thread_id,
        namespace, source, msg_count, turns: [{ref, said, ts, by, content,
        truncated}], deletable}`.

        `deletable` says whether the caller may delete the session with
        `delete()`. `found` is False for a missing thread, and on a `ref`
        read for a turn the caller may not read.
        """
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update(_session_field(thread_id, ref))
        if ref is not None:
            payload.update({"window": window, "max_chars": max_chars})
        else:
            payload.update(
                {
                    "include_messages": include_messages,
                    "limit": limit,
                    "offset": offset,
                    "order": order,
                }
            )
        return await self._agent.transport.post("/v1/conversation.get", payload)

    async def update(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Rename / relabel one thread.

        Updates `title` and/or `metadata` and/or `run_id` on an existing
        thread. At least one must be passed (no-op calls 400). `run_id=""`
        detaches the thread from its run; `"-"` keeps it, as an unset field
        does. Returns `{updated: bool, thread_id, updated_at}` —
        `updated=False` means the thread doesn't exist.
        """
        payload: dict[str, Any] = self._identity(agent_id)
        payload["thread_id"] = thread_id
        if title is not None:
            payload["title"] = title
        if metadata is not None:
            payload["metadata"] = metadata
        if run_id is not None:
            payload["run_id"] = run_id
        return await self._agent.transport.post("/v1/conversation.update", payload)

    async def delete(
        self,
        thread_id: str | None = None,
        *,
        ref: str | None = None,
        confirm_thread_id: str,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete one session for good: every agent's turns, the thread row, their
        embeddings and the turns kept for memory extraction. Memories learned from
        it stay.

        Name the session by `thread_id` or by a search hit's `ref` (exactly
        one). `confirm_thread_id` must equal the session id — `thread_id`, or
        the id inside `ref` — guarding against accidental deletes.

        An admin of the namespace may delete any session; any other writer only
        one they wrote all of (403 when they wrote part of it, 404 when none). A
        search hit's or `get()`'s `deletable` says which sessions the caller may
        delete. The answer names the erasure saga (`erasure_id`, `status`);
        `erasure.status` follows one that has not finished.

        For user- or namespace-wide erasure use the `erasure.*` family.
        """
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update(_session_field(thread_id, ref))
        payload["confirm_thread_id"] = confirm_thread_id
        return await self._agent.transport.post("/v1/conversation.delete", payload)

    async def list(
        self,
        thread_id: str,
        *,
        run_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Paginated chronological listing of a thread's history."""
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update(
            {
                "thread_id": thread_id,
                "limit": limit,
            }
        )
        if run_id is not None:
            payload["run_id"] = run_id
        if cursor is not None:
            payload["cursor"] = cursor
        return await self._agent.transport.post("/v1/conversation.list", payload)

    async def search(
        self,
        query: str = "",
        *,
        phrase: str | None = None,
        search_mode: Literal["hybrid", "semantic", "lexical"] | None = None,
        order: Literal["relevance", "recent"] | None = None,
        since: str | date | None = None,
        until: str | date | None = None,
        repo: str | None = None,
        mine: bool = False,
        namespace_scope: Literal["this", "all_mine"] | None = None,
        thread_id: str | None = None,
        role: ChatRole | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        top_k: int = 20,
    ) -> dict[str, Any]:
        """Search past sessions' user and assistant turns by words, phrase or meaning.

        Turns come from the recorded conversations and from the turns kept
        for memory extraction. In a namespace that is not the caller's own
        and does not record conversations, only the caller's own sessions
        are searched. Pass at least one of `query`, `phrase`, `since`/`until`
        or `thread_id`; an empty `query` lists by the other filters, newest
        first.

        - `phrase`: only turns holding this exact phrase (case-insensitive,
          whole words), in every mode.
        - `search_mode`: `"hybrid"` (the server default) fuses the words
          ranking (BM25 over the whole turn) and the meaning ranking;
          `"lexical"` is words only; `"semantic"` is meaning only, over
          recorded conversations, and needs a `query`.
        - `order`: `"relevance"` (needs a `query`) or `"recent"`; unset,
          relevance with a query and newest first without one.
        - `since` / `until`: a date, a datetime or ISO text; a naive time is
          UTC, and a bare `until` date covers that whole day.
        - `repo`: only turns stamped with this repository id (`repo:<id>` or
          `<id>`), ranked by words alone.
        - `mine=True`: only the sessions the caller wrote.
        - `namespace_scope`: `"this"` reads this namespace only; the server
          default `"all_mine"` also reads the caller's other namespaces.
        - `thread_id`, `role`, `run_id`: one thread, one speaker, one run.

        Each hit carries a `ref` (read around it with `get(ref=...)`), who
        `said` the turn, who wrote the session (`by`), an excerpt centred on
        the match, its `source` (`conversation` or `evidence`) and whether
        the caller may delete its session (`deletable`). An empty answer says
        why in `empty_note`.
        """
        has_text = bool(query.strip() or (phrase or "").strip())
        if not (has_text or since is not None or until is not None or thread_id):
            raise ValueError(
                "conversation.search needs a query, a phrase, a since/until window or a thread_id"
            )
        payload: dict[str, Any] = self._identity(agent_id)
        payload.update({"query": query, "top_k": top_k})
        optional = {
            "phrase": phrase,
            "search_mode": search_mode,
            "order": order,
            "since": _iso(since),
            "until": _iso(until),
            "repo": repo,
            "namespace_scope": namespace_scope,
            "thread_id": thread_id,
            "role": role,
            "run_id": run_id,
        }
        # Only what the caller set goes on the wire; the server's defaults apply to the rest.
        payload.update({k: v for k, v in optional.items() if v is not None})
        if mine:
            payload["mine"] = True
        return await self._agent.transport.post("/v1/conversation.search", payload)
