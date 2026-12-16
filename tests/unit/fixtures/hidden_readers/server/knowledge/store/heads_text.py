"""Two readers of document text `test_hidden_text_readers.py` must find: one reads the
Postgres head row's text, one reads whatever columns its caller names."""

from typing import Any

from server.core import pg


async def head_text(org: str, source_uri: str) -> Any:
    return await pg.fetchval(
        "SELECT row->>'content' FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2",
        org,
        source_uri,
    )


async def projected(org: str, *, columns: list[str]) -> Any:
    return await pg.fetch(f"SELECT {', '.join(columns)} FROM loom.documents_view", org)
