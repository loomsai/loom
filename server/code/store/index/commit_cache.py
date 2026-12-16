"""Statements over loom.code_commit_cache: the per-commit payloads of the code ops
(`server.code.app.commit_cache.CommitCache`'s second level), one row per (org,
namespace, key) and indexed commit. The table's TTL only bounds space: the key and the
commit fix the answer, so a read takes no age bound."""

from __future__ import annotations

from server.code.store.index.base import CodeRepoBase

COMMIT_CACHE_TABLE = "loom.code_commit_cache"
# Every column a writer sends; `created_at` is the DDL's (the ReplacingMergeTree version).
COMMIT_CACHE_COLUMNS: tuple[str, ...] = ("org", "namespace", "key", "commit", "kind", "payload")


class CommitCacheMixin(CodeRepoBase):
    """CommitCache's rows."""

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        """The newest payload stored under `key` for `commit`, or None."""
        row = await self._ch.query_one(
            f"SELECT payload FROM {COMMIT_CACHE_TABLE} "
            "WHERE org = {org:String} AND namespace = {ns:String} AND key = {key:String} "
            "AND commit = {commit:String} "
            "ORDER BY created_at DESC LIMIT 1",
            params={"org": org, "ns": ns, "key": key, "commit": commit},
        )
        return None if row is None else str(row["payload"])

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        """One payload row, async-inserted without waiting: a lost row costs one rebuild."""
        values = (org, ns, key, commit, kind, payload)
        await self._ch.insert(
            COMMIT_CACHE_TABLE,
            [dict(zip(COMMIT_CACHE_COLUMNS, values, strict=True))],
            settings={"async_insert": 1, "wait_for_async_insert": 0},
        )
