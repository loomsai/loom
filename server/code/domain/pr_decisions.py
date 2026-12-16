"""A repository's PR decision switches: whether coding agents are offered a decisions
block for its PRs, and whether Loom reads decisions back from merged PR descriptions.

Both live in one `code_index_state` row of the repository's trunk code namespace
(`server.code.app.pr_decisions_state`): the row's value mirrors the offers switch, and its
detail is the JSON object `detail_of` writes. The row names no person: who set the
switches is in the op's audit row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from server.code.domain.index.repos import RepoConfig
from server.core.datetimes import iso_utc_ms, parse_iso_dt


@dataclass(frozen=True, slots=True)
class PrDecisionsState:
    """The stored switches, and when they were last set."""

    offers: bool = True
    read_back: bool = False  # stored off; no op sets it
    read_back_since: datetime | None = None  # naive UTC; set when read_back turns on
    set_at: datetime | None = None  # naive UTC


DEFAULT: Final = PrDecisionsState()

# The PR sources whose merged PRs carry a description read-back reads: `forge: git` reads
# commits from the mirror's history.
READ_BACK_FORGES: Final = frozenset({"github", "forgejo"})

# Where a merged PR's queued description stands (`loom.code_pr_decision_reads.state`).
ReadState = Literal["queued", "read", "skipped"]

OFFERS_GH: Final = (
    "Coding agents with the Loom plugin are offered a decisions block for PRs opened in {repo}, "
    "and loom pr decisions prints one; a person or agent applies it with gh. Off: agents get no "
    "offer and loom pr decisions prints no block for {repo}'s PRs."
)
OFFERS_PASTE: Final = (
    "loom pr decisions prints a decisions block to paste into PR descriptions in {repo}. "
    "Off: it prints none."
)


def parse(value: str | None, detail: str | None) -> PrDecisionsState:
    """The stored switches; DEFAULT for no row (`value` None). The value holds the offers
    switch; a detail that is not a JSON object reads read-back as off, so a maintainer's
    offers off holds and nothing is read back on a guess."""
    if value is None:
        return DEFAULT
    offers = value != "off"
    try:
        got = json.loads(detail or "")
    except ValueError:
        got = None
    if not isinstance(got, dict):
        return PrDecisionsState(offers=offers)
    read_back = got.get("read_back") is True
    return PrDecisionsState(
        offers=offers,
        read_back=read_back,
        read_back_since=parse_iso_dt(got.get("read_back_since")) if read_back else None,
        set_at=parse_iso_dt(got.get("set_at")),
    )


def detail_of(state: PrDecisionsState) -> str:
    """The row's detail: the switches and their times as ISO-8601 UTC with `Z`, null when
    unset."""
    return json.dumps(
        {
            "offers": state.offers,
            "read_back": state.read_back,
            "read_back_since": iso_utc_ms(state.read_back_since) or None,
            "set_at": iso_utc_ms(state.set_at) or None,
        },
        sort_keys=True,
    )


def switched(
    prev: PrDecisionsState, offers: bool | None, read_back: bool | None, *, now: datetime
) -> PrDecisionsState:
    """The switches after a call: an omitted one (None) keeps its value. `read_back_since`
    is `now` when read-back turns on, the stored time while it stays on, None when off."""
    rb = prev.read_back if read_back is None else read_back
    since = (prev.read_back_since if prev.read_back else now) if rb else None
    return PrDecisionsState(prev.offers if offers is None else offers, rb, since, now)


def same_switches(a: PrDecisionsState, b: PrDecisionsState) -> bool:
    return (a.offers, a.read_back) == (b.offers, b.read_back)


def repo_name(cfg: RepoConfig) -> str:
    """`owner/name` as the entry spells it: a Forgejo entry's `host/owner/name` loses its
    host."""
    return "/".join(cfg.repo.split("/")[-2:])


def offers_sentence(repo: str, pr_source: str) -> str:
    """What offers do for `repo` (`owner/name`) and what off changes: the gh wording where
    its PRs are on GitHub, else the paste wording."""
    return (OFFERS_GH if pr_source == "github" else OFFERS_PASTE).format(repo=repo)
