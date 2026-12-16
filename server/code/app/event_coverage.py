"""The out-of-date-check coverage of one repository entry.

It checks no grant: the caller resolves the entry (`memory_links.entry_for_tag`) and
gates it on what the caller may read before it asks, since the coverage names the
repository and its forge host.
"""

from __future__ import annotations

from server.code.app.memory_links import indexed_head
from server.code.domain.event_coverage import EventCoverage, coverage_cause, coverage_for
from server.code.domain.index.repos import RepoConfig


async def event_coverage(org: str, tag: str, *, cfg: RepoConfig | None) -> EventCoverage:
    """The coverage of `cfg`, the trunk entry the caller resolved for the `repo:` tag `tag`
    and may read; None: the repository is not indexed here. The entry's indexed head is
    read only when the answer turns on it. Not cached."""
    cause = coverage_cause(cfg, has_head=False)
    if cause == "awaiting_first_index" and cfg and await indexed_head(org, cfg.namespace):
        cause = coverage_cause(cfg, has_head=True)
    return coverage_for(cfg, cause, tag=tag)
