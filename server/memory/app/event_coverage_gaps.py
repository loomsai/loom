"""Why out-of-date checks do not run for the repositories whose memories name a PR or
issue, by cause, as `/v1/health` and `loom doctor` report it.

Each process re-reads the causes on the code_repos refresh timer (`refresh`); the
`out_of_date_checks_<cause>` health problems read that snapshot (`gaps`) and never
ClickHouse. A repository whose memories name no PR or issue raises nothing, and neither
does one that is not indexed here: on a shared Loom most repositories the plugins tag are
not, so that is the normal state, and the per-namespace surfaces say it.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app import memory_links as code
from server.code.domain.event_coverage import (
    CAUSES,
    STATE_WORDS,
    CoverageCause,
    coverage_cause,
    display_repo,
    forge_host,
)
from server.code.domain.index.repos import RepoConfig, configured_repos, registry_unread
from server.memory.store import event_refs as store
from server.settings import settings

log = logging.getLogger(__name__)

# One row per cause: its words and the repositories it holds for. None until the first
# read.
_GAPS: tuple[dict[str, Any], ...] | None = None


async def refresh(ch: Any | None = None) -> None:
    """Re-read which causes keep out-of-date checks from the repositories whose memories
    name a PR or issue: one read of those repositories and one of the indexed heads. With
    the link worker off nothing writes or keeps the refs, so the snapshot is that one
    cause, naming no repository. Until the registry is first read the snapshot stays as
    it was. Never raises: a failed read keeps the last snapshot."""
    global _GAPS
    if registry_unread():
        return
    try:
        _GAPS = await _read_gaps(ch)
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        log.warning("out-of-date checks: coverage gaps not re-read: %s", e)


async def _read_gaps(ch: Any | None) -> tuple[dict[str, Any], ...]:
    entries = {(cfg.org, cfg.namespace): cfg for cfg in configured_repos()}
    if not entries:
        return ()  # no repository is indexed: nothing can be checked, nothing to report
    if not settings.memory_code_links_enabled:
        return (_row("link_worker_off", []),)
    repos = await store.ref_repos(ch=ch)
    if not repos:
        return ()
    heads = await code.git_heads(ch)
    by_cause: dict[CoverageCause, list[RepoConfig]] = {}
    for key in repos:
        cfg = entries.get(key)
        cause = coverage_cause(cfg, has_head=bool(heads.get(key)))
        # an entry removed since its refs were written is not indexed: no problem
        if cfg is not None and cause and cause != "repo_not_indexed":
            by_cause.setdefault(cause, []).append(cfg)
    return tuple(_row(cause, by_cause[cause]) for cause in CAUSES if cause in by_cause)


def _row(cause: CoverageCause, entries: list[RepoConfig]) -> dict[str, Any]:
    """The problem row of `cause` for these entries, in the plain words the problem
    collector formats. `{host}` stays in the reason, and the hosts ride apart, so that
    only the doctor names them: `/v1/health` answers anyone."""
    text = CAUSES[cause]
    hosts = {forge_host(cfg) for cfg in entries} if "{host}" in text.reason else set()
    return {
        "cause": cause,
        "word": STATE_WORDS[text.state],
        "reason": text.reason,
        "hosts": tuple(sorted(hosts - {""})),
        "setting": text.setting,
        "action": text.action,
        "names": tuple(sorted(display_repo(cfg) for cfg in entries)),
    }


def gaps() -> tuple[dict[str, Any], ...] | None:
    """The rows of the last read, one per cause; None before the first read."""
    return _GAPS


def reset_for_tests() -> None:
    global _GAPS
    _GAPS = None
