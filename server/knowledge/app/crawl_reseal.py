"""Root rotation carries crawl source approvals without changing authority."""

from __future__ import annotations

from typing import Any

from server.auth.source_registration import PURPOSE, check_scope
from server.core.ch import get_client, set_query_tag
from server.core.secrets_at_rest import resealed, unseal
from server.knowledge.app import sources as source_ops
from server.knowledge.store import sources as source_store
from server.settings import settings


async def approvals(*, dry_run: bool, ch: Any) -> tuple[int, list[str]]:
    if ch is not get_client():
        raise RuntimeError("crawl_reseal_target_mismatch")
    set_query_tag("knowledge.crawl.reseal.approvals")
    count, scanned, after, lost = 0, 0, ("", "", ""), []
    while page := await source_store.crawl_approval_page(
        after, maximum=settings.knowledge_crawl_registry_page_size, ch=ch
    ):
        scanned += len(page)
        if scanned > settings.knowledge_crawl_registry_scan_limit:
            raise RuntimeError("crawl_reseal_scan_bound")
        for org, ns, name in page:
            n, unreadable = await _approvals(org, ns, name, dry_run=dry_run, ch=ch)
            count += n
            if unreadable:
                lost.append("/".join((org, ns, name)))
        after = page[-1]
    return count, lost


async def _approvals(
    org: str,
    namespace: str,
    name: str,
    *,
    dry_run: bool,
    ch: Any,
) -> tuple[int, bool]:
    count, unreadable = 0, False
    async with source_ops.sources_lease(org, namespace):
        rows = await source_store.crawl_approval_values(
            org,
            namespace,
            name,
            maximum=settings.knowledge_crawl_registry_scan_limit,
            ch=ch,
        )
        for row in rows:
            encoded = str(row["approval_enc"])
            if not unseal(PURPOSE, encoded, warn=False):
                # Reported, and the name's other envelopes are still resealed.
                unreadable = True
                continue
            # Validate source-bound historical metadata without requiring a live grant.
            check_scope(encoded, org=org, namespace=namespace, source_id=row["source_id"])
            new = resealed(PURPOSE, encoded)
            if new is not None:
                count += 1
                if not dry_run:
                    await source_store.reseal_crawl_approval(
                        org,
                        namespace,
                        row["source_id"],
                        encoded,
                        new,
                        ch=ch,
                    )
    return count, unreadable
