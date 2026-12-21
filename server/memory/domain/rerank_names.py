"""What a request's `rerank` or a namespace's `rerank_endpoint` may name.

Loom never posts candidate text to a URL a caller sends. The choices are ""
(the default), "none", a built-in reranker (`builtin:openai[:<model>]`,
`builtin:cohere[:<model>]`, `builtin:local[:<alias>]`), or the name of an endpoint
the operator configured in LOOM_RERANK_ENDPOINTS_JSON. code.search takes one more,
`builtin:pick`.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated

from pydantic import AfterValidator

from server.settings import (
    is_builtin_cohere,
    local_rerank_alias,
    local_rerank_refusal,
    settings,
)

BUILTIN_OPENAI = "builtin:openai"
# code.search alone: one call of the deployment's pick model chooses, among the header
# lines of the first ranked units, the definitions an issue's fix changes, and says how
# sure it is (server/code/app/search/rerank.py).
BUILTIN_PICK = "builtin:pick"
# not a setting: the candidates builtin:local scores. On one ONNX thread jina-v1-tiny scores
# 30 dense 300-character excerpts in 2.8 s, so two fit one 8 s timeout and the one waiter
# (`_Turns`) still runs.
LOCAL_RERANK_TOP = 30


def scored_top(endpoint: str, top: int) -> int:
    """How many of the first `top` candidates the reranker `endpoint` orders: at most
    LOCAL_RERANK_TOP for `builtin:local[:<alias>]`, all of them for any other."""
    return min(top, LOCAL_RERANK_TOP) if local_rerank_alias(endpoint) is not None else top


def is_builtin(name: str) -> bool:
    """`builtin:openai` / `builtin:cohere`, optionally with `:<model>`, or `builtin:local`
    with no alias or a pinned one. A stored `builtin:local` on an install without
    fastembed, or naming an alias `local_rerankers` does not list, stays one: each search
    then says in `degraded` why it was not reranked."""
    return (
        name == BUILTIN_OPENAI
        or name.startswith(BUILTIN_OPENAI + ":")
        or is_builtin_cohere(name)
        or local_rerank_alias(name) is not None
    )


def is_rerank_choice(name: str) -> bool:
    """True when `name` is one a request or a namespace may send."""
    return name in ("", "none") or is_builtin(name) or name in settings.rerank_endpoint_map()


def check_rerank_name(value: str, *, pick: bool = False) -> str:
    """The stripped choice, or ValueError (a 422) listing what may be sent. `pick`
    admits `builtin:pick`."""
    name = value.strip()
    if pick and name == BUILTIN_PICK:
        return name
    why = settings.gateway_required_by()
    if why and is_builtin_cohere(name):
        # Cohere's own API takes no gateway; the reranker would fail open unseen. The
        # local reranker is suggested only by a name that runs here (the default alias,
        # else the first one served), so the advice is no second 422.
        served = settings.local_reranker_aliases()
        names = ["builtin:local", *(f"builtin:local:{alias}" for alias in served)]
        local = next((n for n in names if not local_rerank_refusal(n, served)), "")
        raise ValueError(
            f"builtin:cohere is refused while {why} is set: rerank with "
            f"builtin:openai{f', {local}' if local else ''} or an endpoint behind the gateway"
        )
    if refusal := local_rerank_refusal(name, settings.local_reranker_aliases()):
        raise ValueError(refusal)  # the reranker would fail open on every search, unseen
    if is_rerank_choice(name):
        return name
    configured = ", ".join(sorted(settings.rerank_endpoint_map())) or "none configured"
    raise ValueError(
        "rerank takes a name, not a URL: '', 'none', 'builtin:openai[:<model>]', "
        f"'builtin:cohere[:<model>]', 'builtin:local[:<alias>]'"
        f"{", 'builtin:pick'" if pick else ''} or a configured endpoint ({configured})"
    )


RerankName = Annotated[str, AfterValidator(check_rerank_name)]
CodeSearchRerankName = Annotated[str, AfterValidator(partial(check_rerank_name, pick=True))]
