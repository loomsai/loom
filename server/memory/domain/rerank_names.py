"""What a request's `rerank` or a namespace's `rerank_endpoint` may name.

Loom never posts candidate text to a URL a caller sends. The choices are ""
(the default), "none", a built-in reranker (`builtin:openai[:<model>]`,
`builtin:cohere[:<model>]`), or the name of an endpoint the operator
configured in LOOM_RERANK_ENDPOINTS_JSON. code.search takes one more,
`builtin:pick`.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated

from pydantic import AfterValidator

from server.settings import is_builtin_cohere, settings

BUILTIN_OPENAI = "builtin:openai"
# code.search alone: one call of the deployment's pick model chooses, among the header
# lines of the first ranked units, the definitions an issue's fix changes, and says how
# sure it is (server/code/app/search/rerank.py).
BUILTIN_PICK = "builtin:pick"


def is_builtin(name: str) -> bool:
    """`builtin:openai` / `builtin:cohere`, optionally with `:<model>`."""
    return (
        name == BUILTIN_OPENAI or name.startswith(BUILTIN_OPENAI + ":") or is_builtin_cohere(name)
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
        # Cohere's own API takes no gateway; the reranker would fail open unseen.
        raise ValueError(
            f"builtin:cohere is refused while {why} is set: rerank with "
            "builtin:openai or an endpoint behind the gateway"
        )
    if is_rerank_choice(name):
        return name
    configured = ", ".join(sorted(settings.rerank_endpoint_map())) or "none configured"
    raise ValueError(
        "rerank takes a name, not a URL: '', 'none', 'builtin:openai[:<model>]', "
        f"'builtin:cohere[:<model>]'{", 'builtin:pick'" if pick else ''} "
        f"or a configured endpoint ({configured})"
    )


RerankName = Annotated[str, AfterValidator(check_rerank_name)]
CodeSearchRerankName = Annotated[str, AfterValidator(partial(check_rerank_name, pick=True))]
