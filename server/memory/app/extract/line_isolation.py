"""Where a captured fact applies, on the write side of a capture.

The extractor labels a fact the user tied to this session or this branch
(`ExtractedFact.scope`); the write stamps its scope tags (`fact_scope.scope_tags`).
Everything that lets one fact or row absorb, fold, deduplicate or replace another then
compares only one scope key (`fact_scope.scope_key`), so "skip the tests this time" never
retires "always run the tests", and the standing rule never absorbs the override:

- the extractor's context holds only the rows in the capture's line (`in_line_rows`);
- the verifier's stored neighbours are the fact's scope key (`same_scope`);
- a scoped fact never takes the key of a row of another scope its writer holds, nor
  one another fact of the batch took (`scoped_keys`): bulk_set makes a fact under a held
  key a new version of that row;
- nothing scoped is stamped until every replica has these rules
  (`hold_scoped_until_fleet`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, Final

from server.auth.machines import fleet_at
from server.core.ch import get_client
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.ttl_cache import MISS, TtlCache
from server.memory.app.pipeline_state import WorkflowState
from server.memory.app.provenance import session_owner
from server.memory.domain import fact_scope
from server.memory.domain.extracted_facts import KEY_MAX_LEN
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.forget_requests import is_forget_request

# The key part of a captured session or branch fact (`scoped_keys`).
SCOPED_KEY_SUFFIX: Final[dict[str, str]] = {"session": "_this_session", "branch": "_this_branch"}
_RESERVED_KEY_RE: Final = re.compile(r"_this_(?:session|branch)(?:_[2-4])?(?=_|$)")

# Whether every replica runs `fact_scope.SCOPE_MIGRATION`: one fleet read per 30 s.
_fleet: TtlCache[str, bool] = TtlCache(30, name="memory.scope_fleet", maxsize=1)


def capture_line(state: WorkflowState) -> ServeLine:
    """The line of work a capture was written on: its `lineage:` tag, else its session;
    its `repo:` and `branch:` tags; its owner's person tag."""
    tags = [str(t) for t in state.extra_tags]
    owner = session_owner()
    person = fact_scope.person_tag(state.org, owner) if owner else ""
    return ServeLine(
        lineage=fact_scope.tag_value(tags, fact_scope.LINEAGE_PREFIX)
        or fact_scope.ascii_lower(state.session_id),
        repo=fact_scope.tag_value(tags, fact_scope.REPO_PREFIX),
        branch=fact_scope.tag_value(tags, fact_scope.BRANCH_PREFIX),
        person=person[len(fact_scope.PERSON_PREFIX) :],
    )


def model_tags(tags: Iterable[str]) -> list[str]:
    """The extractor's tags without those a scope key reads (`fact_scope.SCOPE_TAG_PREFIXES`):
    only the scope label it gives (`scope_tags_of`) and the capture's own `repo:`, `branch:`
    and `lineage:` tags scope a fact."""
    return [t for t in map(str, tags) if not t.startswith(fact_scope.SCOPE_TAG_PREFIXES)]


def scope_tags_of(fact: dict[str, Any], state: WorkflowState) -> list[str]:
    return fact_scope.scope_tags(str(fact.get("scope") or ""), state.extra_tags)


def write_key(fact: dict[str, Any], state: WorkflowState) -> tuple[str, ...]:
    """The scope key the fact's row will have."""
    return fact_scope.scope_key([*scope_tags_of(fact, state), *state.extra_tags], state.session_id)


def write_id(fact: dict[str, Any], state: WorkflowState) -> str:
    return "|".join(write_key(fact, state))


def in_line_rows(rows: Sequence[Any], line: ServeLine | None) -> list[Any]:
    """The memory rows a request on `line` is served; every row with no line."""
    if line is None:
        return list(rows)
    return [r for r in rows if fact_scope.in_line(r.tags, r.session_id, line)]


def same_scope(rows: Iterable[Any], key: tuple[str, ...]) -> list[Any]:
    """The memory rows of scope key `key`."""
    return [r for r in rows if fact_scope.scope_key(r.tags, r.session_id) == key]


def _is_scoped_label(fact: dict[str, Any]) -> bool:
    return str(fact.get("scope") or "") in SCOPED_KEY_SUFFIX


async def _scope_fleet_ready() -> bool:
    ready = _fleet.get("fleet", MISS)
    if ready is MISS:
        ready = await fleet_at(get_client(), fact_scope.SCOPE_MIGRATION)
        _fleet.put("fleet", ready)
    return bool(ready)


async def hold_scoped_until_fleet(state: WorkflowState) -> None:
    """Drop the session and branch facts while a replica that predates
    `fact_scope.SCOPE_MIGRATION` still serves: it could fold an everywhere write into a
    scoped row. Such a fact is one the older prompt never extracts."""
    held = [f for f in state.extracted_facts if _is_scoped_label(f)]
    if not held or await _scope_fleet_ready():
        return
    from server.memory.app.drops import record_drop

    state.extracted_facts = [f for f in state.extracted_facts if not _is_scoped_label(f)]
    record_drop(state.org, state.namespace, "extract.scope", "fleet_not_ready", n=len(held))


def unscoped_key(key: str) -> str:
    """`key` without a reserved scoped part (`_this_session`, `_this_branch_2`, ...)."""
    return _RESERVED_KEY_RE.sub("", key) or key


def _candidates(key: str, scope: str) -> list[str]:
    sfx = SCOPED_KEY_SUFFIX[scope]
    stem = unscoped_key(key)[: KEY_MAX_LEN - len(sfx) - 2].rstrip("_")
    return [stem + sfx, *(f"{stem}{sfx}_{n}" for n in (2, 3, 4))]


async def scoped_keys(state: WorkflowState, *, newest_wins: bool) -> list[dict[str, Any]]:
    """The facts with the keys they are written under. A capture writes under one
    identity, and a fact under a key that identity holds becomes a new version of that
    row, so a scoped fact never takes the key of a row of another scope: it is keyed
    `<key>_this_session` / `<key>_this_branch`, or `_2`..`_4` of it when that is held
    under another scope, and dropped (`extract.scope`/`no_free_key`) when all four are.
    Two scoped facts of the batch share a key only when the batch keeps the later alone
    (`newest_wins`, or both keyed from a single-valued relation); any other second fact
    takes the next free key here, as the write's own `_2` (`_disambiguate_key`) checks
    only the batch's keys, never the held rows. An everywhere fact loses a reserved part
    the model copied. Reads the candidates' rows once, only for a capture that holds a
    scoped fact; a failed read refuses the capture, which is retried."""
    import server.memory.store as memory_repo

    facts = [dict(f) for f in state.extracted_facts]
    scoped: list[tuple[dict[str, Any], list[str], tuple[str, ...]]] = []
    for fact in facts:
        key = str(fact.get("key") or "")
        if not key or is_forget_request(fact):
            continue  # a forget entry names the key it retires
        scope = fact_scope.fact_scope_of(scope_tags_of(fact, state))
        if scope == "everywhere":
            fact["key"] = unscoped_key(key)
        else:
            scoped.append((fact, _candidates(key, scope), write_key(fact, state)))
    if not scoped:
        return facts
    ident = (state.org, state.namespace, state.agent, state.user_id, state.session_id)
    keys = list(dict.fromkeys(c for _, cands, _ in scoped for c in cands))
    try:
        rows = await memory_repo.memory_rows_by_identity_keys(
            [(*ident, k) for k in keys], ch=get_client(), sequential=True
        )
    except LoomServerError:
        raise
    except Exception as e:
        raise BackendUnavailableError(
            "memory.set_from_messages could not read the live rows of its scoped keys;"
            " nothing was written"
        ) from e
    held = {ik[5]: fact_scope.scope_key(r.tags, r.session_id) for ik, r in rows.items()}
    # A key a fact of the batch took -> who may take it too: the facts of its scope key
    # when the batch keeps the later alone, else nobody (a token of that fact's own).
    claimed: dict[str, object] = {}
    dropped: set[int] = set()
    for fact, cands, wk in scoped:
        share = wk if newest_wins or fact.get("key_from_relation") else object()
        free = next(
            (c for c in cands if held.get(c, wk) == wk and claimed.get(c, share) == share), None
        )
        if free is None:
            from server.memory.app.drops import record_drop

            record_drop(state.org, state.namespace, "extract.scope", "no_free_key", item=cands[0])
            dropped.add(id(fact))
            continue
        claimed[free] = share
        fact["key"] = free
    return [f for f in facts if id(f) not in dropped]
