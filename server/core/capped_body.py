"""A streamed HTTP answer's body read up to a byte bound, for every client that reads one."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx


async def read_capped(resp: httpx.Response, max_bytes: int) -> bytes | None:
    """A streamed answer's body, or None once it passes `max_bytes`: the rest is
    never read."""
    body = bytearray()
    async for piece in resp.aiter_bytes():
        body.extend(piece)
        if len(body) > max_bytes:
            return None
    return bytes(body)
