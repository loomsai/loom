"""Two call sites `test_hidden_text_readers.py` must report: neither says how its text is
served."""

from typing import Any

from server.knowledge.store import heads_text


async def head_text_unmarked() -> Any:
    return await heads_text.head_text("acme", "doc.md")


async def projected_unmarked() -> Any:
    return await heads_text.projected("acme", columns=["source_uri", "content"])


async def projected_marked() -> Any:
    # served: hidden_text.served
    return await heads_text.projected("acme", columns=["content"])
