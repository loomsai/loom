"""The `pr_decisions` state row of a repository's trunk code namespace: its PR decision
switches (`server.code.domain.pr_decisions`), read by `decision.pr_block` and `code.repos`
and written by `code.repo.set_pr_decisions`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.code.api.models_repos import CodeRepoPrDecisions, CodeRepoPrDecisionsEffects
from server.code.domain import pr_decisions as pd
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core.datetimes import iso_utc_ms

STATE_KEY: Final = "pr_decisions"


def switches_of(entry: Mapping[str, Any] | None) -> pd.PrDecisionsState:
    """The switches a `pr_decisions` state entry holds, as the store or a listing's status
    reads it; DEFAULT for no entry."""
    return pd.parse(entry.get("value"), entry.get("detail")) if entry else pd.DEFAULT


async def read_state(org: str, trunk: str) -> pd.PrDecisionsState:
    """The trunk's switches (DEFAULT with no row). Raises when the read fails: each caller
    chooses how a failed read degrades."""
    got = await CodeRepo().state_entries([(org, trunk)], STATE_KEY)
    return switches_of(got.get((org, trunk)))


async def write_state(org: str, trunk: str, state: pd.PrDecisionsState) -> None:
    await CodeRepo().set_state(
        org, trunk, STATE_KEY, "on" if state.offers else "off", detail=pd.detail_of(state)
    )


def view(
    cfg: RepoConfig, trunk: str, state: pd.PrDecisionsState, *, undecided: int | None
) -> CodeRepoPrDecisions:
    """What the card and the op answer: the offers switch, its sentence, the count, and
    when the switches were set."""
    return CodeRepoPrDecisions(
        namespace=trunk,
        offers=state.offers,
        effects=CodeRepoPrDecisionsEffects(
            offers=pd.offers_sentence(pd.repo_name(cfg), cfg.pr_source)
        ),
        undecided=undecided,
        set_at=iso_utc_ms(state.set_at),
    )
