"""Whether out-of-date checks run for a repository and, when they do not, why and who
fixes it: the coverage `code.index_status`, the health problems and `loom doctor` report.

A memory is out of date when a PR or issue it calls unfinished merged or closed after it
was written. Checking that needs the repository indexed here, a forge Loom reads PR
history from, PR history and the memory link worker on, the entry's first index done, and
for closed issues a GitHub token and issue sync. `coverage_cause` checks them in that
order (the entry, the forge, the global switches, then the entry's own state), so the fix
it names always cures the cause it reports.

Pure: no I/O. Nothing here imports `server.memory`, whose models import these types.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from server.code.domain.index.remote import parse_remote, repo_tag
from server.code.domain.index.repos import RepoConfig
from server.settings import settings

CoverageState = Literal["on", "partial", "off"]
CoverageCause = Literal[
    "",
    "repo_not_indexed",
    "forge_unsupported",
    "pr_history_off",
    "link_worker_off",
    "awaiting_first_index",
    "forge_merged_only",
    "no_github_token",
    "added_without_token",
    "issue_sync_off",
]


class EventCoverage(BaseModel):
    # The repository: `github.com/o/r`, the host kept for any other forge; '' when only
    # its tag is known.
    repo: str
    # The `repo:<10 hex>` tag the coding plugins put on the repository's memories.
    repo_tag: str
    # `on`: merged and closed PRs and issues are checked; `partial`: merged PRs only;
    # `off`: nothing is checked.
    state: CoverageState
    # Why coverage is not on ('' when it is).
    cause: CoverageCause = ""
    # The cause in words, such as `PR history is off`.
    reason: str = ""
    # The server setting that cures the cause, when one does.
    setting: str = ""
    # The fix when it is not a setting, or `nothing to do`.
    action: str = ""
    # The status line: `on`, or the state, the repository, the reason and who fixes it.
    line: str = ""


class OutOfDateGap(BaseModel):
    """The startup gap line: why out-of-date checks are off or partial here, and who fixes
    it."""

    state: Literal["off", "partial"]
    feature: str  # "out-of-date checks" | "out-of-date checks (merged PRs only)"
    cause: str  # EventCoverage.reason
    fix: str  # fix_text(coverage): "the Loom operator sets <setting>", or the action
    # No ref row can exist (the org indexes no repository, or the link worker is off):
    # shown once per namespace and cause, else at most weekly.
    once: bool = False


@dataclass(frozen=True, slots=True)
class CauseText:
    """What one coverage cause reads as on every surface."""

    state: Literal["off", "partial"]
    reason: str  # may hold `{host}`, the forge host of the repository's remote
    setting: str = ""  # the server setting that cures it
    action: str = ""  # what to do about it when no setting does


NOTHING = "nothing to do"
# Adding a repository creates a namespace, its first admin grant and an indexing job, so an
# agent never does it unasked.
_INDEX_IT = "tell the user, and index it only at their request (code.repo.add)"

CAUSES: dict[CoverageCause, CauseText] = {
    "repo_not_indexed": CauseText(
        "off", "this repository is not indexed on this Loom", action=_INDEX_IT
    ),
    "forge_unsupported": CauseText(
        "off", "{host} remotes have no PR history in Loom", action=NOTHING
    ),
    "pr_history_off": CauseText(
        "off", "PR history is off", setting="LOOM_CODE_PR_HISTORY_ENABLED=true"
    ),
    "link_worker_off": CauseText(
        "off", "memory code links are off", setting="LOOM_MEMORY_CODE_LINKS_ENABLED=true"
    ),
    "awaiting_first_index": CauseText("off", "its first index has not finished", action=NOTHING),
    "forge_merged_only": CauseText(
        "partial", "{host} remotes have merged PRs only in Loom", action=NOTHING
    ),
    "no_github_token": CauseText(
        "partial",
        "no GitHub token",
        setting="LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
    ),
    "added_without_token": CauseText(
        "partial", "it was added without a GitHub token", action=NOTHING
    ),
    "issue_sync_off": CauseText(
        "partial", "issue sync is off", setting="LOOM_CODE_GH_ITEMS_ENABLED=true"
    ),
}

# The word a line opens with for a coverage that is not on.
STATE_WORDS = {"off": "unavailable", "partial": "partial"}


def coverage_cause(cfg: RepoConfig | None, *, has_head: bool) -> CoverageCause:
    """Why out-of-date checks do not fully run for the repository entry `cfg` (None: the
    repository is not indexed here); '' when they do. `has_head`: the entry's first index
    has finished (its `git_head` is set)."""
    if cfg is None:
        return "repo_not_indexed"
    if not cfg.pr_source:
        return "forge_unsupported"
    if not settings.code_pr_history_enabled:
        return "pr_history_off"
    if not settings.memory_code_links_enabled:
        return "link_worker_off"
    # A configured entry's first index waits for `loom code backfill`; a self-service one
    # builds its own (`bootstrap.awaits_first_index`).
    if cfg.source != "registry" and not has_head:
        return "awaiting_first_index"
    if cfg.pr_source != "github":
        return "forge_merged_only"  # a Forgejo host or git history: merged PRs, no issues
    if not cfg.github_token:
        # A self-service entry takes only the token given when it was added, never
        # LOOM_CODE_GITHUB_TOKEN, so telling the operator to set that would change nothing.
        return "added_without_token" if cfg.source == "registry" else "no_github_token"
    if not settings.code_gh_items_enabled:
        return "issue_sync_off"
    return ""


def forge_host(cfg: RepoConfig) -> str:
    """The host of the entry's remote, read as `RepoConfig.provider` reads it; '' when
    neither the remote nor the repository parses."""
    for value in (cfg.git_remote, cfg.repo):
        if not value:
            continue
        try:
            return parse_remote(value).host
        except ValueError:
            pass
    return ""


def display_repo(cfg: RepoConfig) -> str:
    """The repository as coverage names it: `github.com/o/r`, or `cfg.repo`, which keeps
    the host of any other forge. Never `cfg.label`, which is org/namespace."""
    return f"github.com/{cfg.repo}" if cfg.provider == "github" else cfg.repo


def fix_text(cov: EventCoverage) -> str:
    """The one fix wording on every surface an agent reads: an agent never edits a server
    setting, so a setting is the operator's. Only `loom doctor` prints `set <setting>`."""
    return f"the Loom operator sets {cov.setting}" if cov.setting else cov.action


def status_line(cov: EventCoverage) -> str:
    """`on`, or `<word>: out-of-date checks for <repo>[ (merged PRs only)] — <reason>; <fix>`
    with ` for <repo>` left out when neither the repository nor its tag is known."""
    if cov.state == "on":
        return "on"
    name = cov.repo or cov.repo_tag
    where = f" for {name}" if name else ""
    part = " (merged PRs only)" if cov.state == "partial" else ""
    return (
        f"{STATE_WORDS[cov.state]}: out-of-date checks{where}{part} — {cov.reason}; {fix_text(cov)}"
    )


def gap_of(cov: EventCoverage) -> OutOfDateGap | None:
    """The startup gap of a coverage that is not on; None when coverage is on or its cause
    has no fix anyone can make. The caller decides whether the gap is shown."""
    if cov.state == "on" or (not cov.setting and cov.action == NOTHING):
        return None
    feature = "out-of-date checks" + (" (merged PRs only)" if cov.state == "partial" else "")
    return OutOfDateGap(state=cov.state, feature=feature, cause=cov.reason, fix=fix_text(cov))


def coverage_for(cfg: RepoConfig | None, cause: CoverageCause, *, tag: str = "") -> EventCoverage:
    """The coverage of the entry `cfg` for `cause`, as a surface that serves one entry to a
    caller who may read it shows it: `{host}` reads the entry's own forge host. `tag` is
    the `repo:` tag the caller asked about, derived from the entry's remote when not
    given. None: the repository is not indexed here and `tag` is all that is known of it."""
    repo = display_repo(cfg) if cfg else ""
    if cfg and not tag:
        tag = repo_tag(cfg.git_remote or cfg.repo)
    if not cause:
        return EventCoverage(repo=repo, repo_tag=tag, state="on", line="on")
    text = CAUSES[cause]
    host = (forge_host(cfg) if cfg else "") or "their"
    cov = EventCoverage(
        repo=repo,
        repo_tag=tag,
        state=text.state,
        cause=cause,
        reason=text.reason.replace("{host}", host),
        setting=text.setting,
        action=text.action,
    )
    cov.line = status_line(cov)
    return cov


# The coverage of an org that indexes no repository.
NO_REPOSITORY = EventCoverage(
    repo="",
    repo_tag="",
    state="off",
    cause="repo_not_indexed",
    reason="no repository is indexed on this Loom",
    action="tell the user, and index one only at their request (code.repo.add)",
)
NO_REPOSITORY.line = status_line(NO_REPOSITORY)
