"""Writes an entry's `tier_lags` row (`server.code.domain.index.tier_lags`) on the host
that holds the mirror: right after the ingest pass fetched the entry, so the row is
counted against the tip just published, and again at the end of the pass's work on it,
so the row holds the lag the pass left behind (a partial pass leaves the entry behind).

Each watermark is counted against the tip the pass fetched, once per (mark, tip) pair: a
pair the row already holds runs no git, and the row is written only when the tip or a
mark moved. Never fails the pass.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from server.code.domain.index import tier_lags
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_ingest")


def max_age_s() -> float:
    """How old an entry's `clone_head` row may be for its lags to read as known: two
    ingest passes, each its interval and its deadline, since a pass cut at its budget
    leaves the entries after the cut to the next pass."""
    return 2.0 * (settings.code_ingest_interval_seconds + settings.code_ingest_max_pass_seconds)


def lag_tiers() -> frozenset[str]:
    """The tiers whose lag is counted: those whose worker is enabled, and none while the
    ingest worker is off, since only its passes refresh `clone_head` and count lags on a
    schedule (a `code.refresh` or CLI pass runs only when something starts it)."""
    from server.code.app.index.tier_health import enabled_tiers

    enabled = enabled_tiers()
    return enabled & frozenset(tier_lags.LAG_TIERS) if "ingest" in enabled else frozenset()


async def publish(repo: CodeRepo, cfg: RepoConfig, tip: str) -> None:
    """Count each of the entry's watermarks against `tip` and write the row when it
    changed."""
    from server.code.app.index import gitrepo
    from server.code.app.index_status import lag_between

    try:
        marks = await repo.get_states(
            cfg.org, cfg.namespace, [*tier_lags.WATERMARK_KEYS, tier_lags.KEY]
        )
        prev = tier_lags.parse(marks.get(tier_lags.KEY, ""))
        kept = prev.lags if prev is not None and prev.tip == tip else {}
        lags: dict[str, tuple[str, int]] = {}
        for key in tier_lags.WATERMARK_KEYS:
            mark = marks.get(key, "")
            if not mark:
                continue
            if key in kept and kept[key][0] == mark and kept[key][1] >= 0:
                lags[key] = kept[key]
            else:
                lags[key] = (mark, await lag_between(gitrepo, cfg.git_dir, mark, tip))
        row = tier_lags.TierLags(tip, lags)
        if prev == row:
            return
        await repo.set_state(cfg.org, cfg.namespace, tier_lags.KEY, row.to_json())
    except Exception as e:  # noqa: BLE001 — the lags are a gauge's input, never the pass's
        logger.debug("code_ingest: tier_lags not published for %s: %s", cfg.namespace, e)
