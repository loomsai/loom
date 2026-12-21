"""The `pr_decisions` state row of a repository's trunk code namespace: its PR decision
switches (`server.code.domain.pr_decisions`), read by `decision.pr_block`, `code.repos`, the
PR history pass and the read-back worker, and written by `code.repo.set_pr_decisions`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.code.api.models_repos import CodeRepoPrDecisions, CodeRepoPrDecisionsEffects
from server.code.domain import pr_decisions as pd
from server.code.domain.event_coverage import forge_host
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core.datetimes import iso_utc_ms
from server.observability import degradations
from server.observability.budget import budget_snapshot
from server.settings import settings

STATE_KEY: Final = "pr_decisions"
HEAD_KEY: Final = "git_head"  # set once the entry's first index finished


def switches_of(entry: Mapping[str, Any] | None) -> pd.PrDecisionsState:
    """The switches a `pr_decisions` state entry holds, as the store or a listing's status
    reads it; DEFAULT for no entry."""
    return pd.parse(entry.get("value"), entry.get("detail")) if entry else pd.DEFAULT


async def read_state(org: str, trunk: str) -> pd.PrDecisionsState:
    """The trunk's switches (DEFAULT with no row). Raises when the read fails: each caller
    chooses how a failed read degrades."""
    got = await CodeRepo().state_entries([(org, trunk)], STATE_KEY)
    return switches_of(got.get((org, trunk)))


async def read_states(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], pd.PrDecisionsState]:
    """The switches of each (org, trunk) of `pairs` that has a `pr_decisions` row, in one
    statement; a pair without a row is absent."""
    got = await CodeRepo().state_entries(pairs, STATE_KEY)
    return {pair: switches_of(entry) for pair, entry in got.items()}


def has_head(state: Mapping[str, Any]) -> bool:
    """The entry's first index finished, as its state rows (`code.index_status`'s `state`)
    hold it."""
    return bool((state.get(HEAD_KEY) or {}).get("value"))


async def head_indexed(org: str, trunk: str) -> bool:
    """The trunk's first index finished, read from its state row."""
    return bool(await CodeRepo().get_state_or_none(org, trunk, HEAD_KEY))


def model_ok() -> bool:
    """A model read-back runs on is configured: `no_model_error`'s rule, under which the
    fake model chosen on purpose runs, as it does for document extraction."""
    from server.memory.app.decision_extract import no_model_error  # memory/app imports code/app

    return no_model_error() == ""


async def write_state(org: str, trunk: str, state: pd.PrDecisionsState) -> None:
    await CodeRepo().set_state(
        org, trunk, STATE_KEY, "on" if state.offers else "off", detail=pd.detail_of(state)
    )


async def view(
    cfg: RepoConfig,
    trunk: str,
    state: pd.PrDecisionsState,
    *,
    has_head: bool,
    undecided: int | None,
) -> CodeRepoPrDecisions:
    """What the card and the op answer: the switches, their sentences, why read-back
    cannot take effect, the count, and when the switches were set."""
    name = pd.repo_name(cfg)
    causes = pd.read_back_causes(cfg, has_head=has_head, model_ok=model_ok())
    host = forge_host(cfg)
    return CodeRepoPrDecisions(
        namespace=trunk,
        offers=state.offers,
        read_back=state.read_back,
        read_back_since=iso_utc_ms(state.read_back_since),
        effects=CodeRepoPrDecisionsEffects(
            offers=pd.offers_sentence(name, cfg.pr_source),
            read_back=pd.read_back_sentence(
                name,
                per_day=settings.code_pr_decisions_max_per_day,
                capped=await _capped(cfg.org, trunk),
            ),
        ),
        inactive_because=causes,
        inactive_lines=[pd.cause_line(c, host) for c in causes],
        undecided=undecided,
        set_at=iso_utc_ms(state.set_at),
    )


async def _capped(org: str, trunk: str) -> bool | None:
    """Whether the trunk has a daily cost cap; None when it could not be read."""
    try:
        snap = await budget_snapshot(org, trunk, serve="stale")
    except Exception as e:  # noqa: BLE001 — the sentence leaves out the cap; the card still renders
        degradations.partial("code", "pr_decisions_cap_unread", e)
        return None
    return snap.cap_source != "uncapped"
