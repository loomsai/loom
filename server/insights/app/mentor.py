"""The store mentors the agent that uses it.

Most ops are callable by name but not listed in the default MCP toolset, and the
guidance an agent has is read before its first call (the primer, the skills) or
after its namespace is already an object store (`namespace.audit`). Nothing else
tells an agent, from what it is actually doing, which plane it is not using.

`mentor_profile(org, namespace, agent)` reads (through `insights.store.mentor`)
the agent's operation counts for the window from `loom.agent_events`, the
namespace facts a rule needs (indexed repos, a tracker source, documents,
records, writers, open conflicts, the row shapes the audit already grades)
and evaluates a fixed rule table: each rule is a hint code, a condition on
those counts, a sentence of at most `HINT_CHARS` naming the situation and the
op (as stored; MCP renders each op for the listing afterwards), and the ops it
recommends. The profile is cached per (org, namespace, agent) for
`settings.mentor_ttl_seconds`; a failed read is None, held briefly, never
raised.

Three channels read it: `context.pack` renders up to three hints as its
`mentor` section; both transports attach one `hint` to a successful
response when a cheap per-call rule fires or a profile hint has not been
shown this session (`call_hint`); `mentor.brief` returns the whole profile
with the evidence per hint. Every hint that reaches a response also reaches
the ledger as `out_hint_code` through `hint_context`, so whether hints are
followed is a query.

A profile counts the calls every user made under the agent, and its hints quote
a repository name and counts from them. So it reaches only a call that reads the
whole namespace. A call narrowed to one user or session gets no `mentor` section
and only the hints fired by its own arguments and result, and its session's
earlier calls for the same user. A token narrowed to one user or session gets no
mentor line at the MCP handshake and is refused `mentor.brief`.

Nothing here writes, refuses or rewrites a call. The rules are the checks a
reviewer would run; when a rule is wrong it is edited, not re-prompted.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from server.core.background import create_deferred_task
from server.core.diagnostics import public_diagnostics
from server.core.ttl_cache import RECENT_USE_S, TtlCache
from server.identity.app.request_scope import request_narrowed
from server.insights.app.mentor_rules import (
    CALL_RULES,
    GETS,
    HUGE_VALUE_CHARS,
    LARGE_VALUE_CHARS,
    PACKS,
    RECORDS_MIN_SAME_PREFIX,
    SEARCHES,
    SETS,
    MentorProfile,
    clip_keeping_note,
    coordination_key,
    coordination_sized,
    evaluate_rules,
    fired_on_writes,
    without_listing_note,
)
from server.insights.store.mentor import ProfileReads
from server.memory.domain.excerpt import EXCERPT_LIMIT
from server.memory.domain.namespace_shapes import EPISODIC_BLOB_CHARS
from server.observability.consumer import INSPECTOR_CONSUMERS, startup_recall
from server.settings import settings

log = logging.getLogger(__name__)

WINDOW_SECONDS_DEFAULT = 7 * 86400
# The pack section: three hints, hard-capped in characters.
PACK_MAX_HINTS = 3
PACK_CHARS = 480
# A failed profile read is remembered this long (bounded by the TTL).
FAILURE_TTL_SECONDS = 300
# The `skipped` label of the repository fact: a profile missing it is kept briefly.
REPOS_FACT = "repos"

# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------


@dataclass
class _Kept:
    """A cached profile (None: the read failed) and the profile hint codes already shown
    to its agent while it is cached. A profile hint says something about the agent's
    week, so it is said once per agent per profile TTL, not once per session: a bot that
    opens forty short sessions an hour would otherwise read the same sentence forty
    times. Per-call rules stay per session; the pack section stays per session."""

    profile: MentorProfile | None
    shown: set[str]


# (org, namespace, agent, window seconds) -> the profile read for it: counts, flags, hint
# codes and names from the server's configuration, never a memory key or a part of one.
_cache: TtlCache[tuple[str, str, str, int], _Kept] = TtlCache(
    lambda: settings.mentor_ttl_seconds, name="insights.mentor_profiles", maxsize=4096
)
# (org, namespace, user, session key) -> the per-call channel's state: the codes shown,
# the hints sent and how often each key was set, for at most `SET_KEYS_MAX` keys. The
# first three are the tenant part of the identity the call is filed under, so one session
# id sent by two of them is two states.
_sessions: TtlCache[tuple[str, str, str, str], dict[str, Any]] = TtlCache(
    6 * 3600.0, name="insights.mentor_sessions", maxsize=8192, fresh_s=RECENT_USE_S
)
_inflight: dict[tuple[str, str, str], asyncio.Task[Any]] = {}
# Warm-ups `warm_profile` did not start because `warm_up_limit()` were in flight.
_not_started = 0

# Callers the mentor never speaks to: the dashboard and the assistant toolset, which
# inspect a namespace for a person rather than use it (and whose connection carries none
# of the tools a hint points at).
_SILENT_CALLERS = frozenset(INSPECTOR_CONSUMERS)
# A profile hint rides only the calls its advice is about:
# the graph hint on a knowledge.get or a code.* result is advice about
# something else. Codes absent here ride every `_CARRIES_PROFILE_HINTS` op.
_HINT_CARRIERS: dict[str, tuple[str, ...]] = {
    "facts_graph_unused": ("memory.", "context.", "facts."),
}
# A profile hint rides only a call an agent makes about its work; telemetry,
# billing, grants and listing calls are not the moment for advice.
_CARRIES_PROFILE_HINTS = (
    "memory.",
    "knowledge.",
    "context.",
    "code.",
    "tracker.",
    "run.",
    "working_memory.",
    "facts.",
    "decision.",
    "procedure.",
    "conversation.",
)


def reset_cache() -> None:
    global _not_started
    _cache.clear()
    _sessions.clear()
    _inflight.clear()
    _not_started = 0


def _cache_put(
    identity: tuple[str, str, str],
    ttl_s: float,
    value: MentorProfile | None,
    *,
    window_seconds: int = WINDOW_SECONDS_DEFAULT,
    started: float | None = None,
) -> None:
    # A fresh profile starts a fresh "already said" set, seeded with the codes the ledger
    # saw this agent shown within the TTL: each uvicorn worker keeps its own set, so a
    # session spread over four workers would read one profile hint four times.
    shown = (value.facts.get("shown_codes") if value is not None else None) or ()
    kept = _Kept(value, {str(c) for c in shown})
    _cache.put((*identity, window_seconds), kept, ttl_s=ttl_s, started=started)


def _kept(org: str, namespace: str, agent: str) -> _Kept | None:
    return _cache.get((str(org), str(namespace), str(agent), WINDOW_SECONDS_DEFAULT))


def cached_profile(org: str, namespace: str, agent: str) -> MentorProfile | None:
    """The live default-window profile if cached; no read otherwise."""
    kept = _kept(org, namespace, agent)
    return kept.profile if kept is not None else None


def _ttl() -> int:
    return int(settings.mentor_ttl_seconds)


def profile_read_applies(org: str, namespace: str) -> bool:
    """Whether a profile is read for this scope: the mentor is on (TTL above 0) and the
    org and namespace are set. Nothing reads a profile otherwise."""
    return _ttl() > 0 and bool(org) and bool(namespace)


def _session(org: str, namespace: str, user_id: str, session_key: str) -> dict[str, Any]:
    key = (org, namespace, user_id, session_key)
    st = _sessions.get(key)
    if st is None:
        st = {"shown": set(), "count": 0, "set_keys": {}}
        _sessions.put(key, st)
    return st


# ---------------------------------------------------------------------------
# The profile read
# ---------------------------------------------------------------------------


def _profile_reads(org: str, namespace: str, agent: str, window_seconds: int) -> ProfileReads:
    """The store's statements for one agent's calls over a window, with the operation
    classes and the size limits the rules count by."""
    return ProfileReads(
        org,
        namespace,
        agent,
        window_seconds,
        ops={"sets": SETS, "gets": GETS, "searches": SEARCHES, "packs": PACKS},
        limits={
            "ttl": max(1, _ttl()),
            "large": LARGE_VALUE_CHARS,
            "huge": HUGE_VALUE_CHARS,
            "advisory": int(settings.memory_value_advisory_chars),
            "clip": EXCERPT_LIMIT,
            "episodic_chars": EPISODIC_BLOB_CHARS,
        },
    )


class _Read:
    """One profile read in progress: the store's reads, the facts being
    filled and the steps that failed."""

    def __init__(self, org: str, namespace: str, agent: str, window_seconds: int) -> None:
        self.org, self.namespace = org, namespace
        self.store = _profile_reads(org, namespace, agent, window_seconds)
        self.usage: dict[str, int] = {}
        self.sessions = 0
        self.facts: dict[str, Any] = {}
        self.skipped: list[str] = []
        self.code_entries: list[Any] = []
        self.code_subjects: list[str] = []
        self.code_namespaces: list[str] = []

    async def guarded(self, name: str, step: Callable[[], Any]) -> None:
        try:
            await step()
        except Exception as exc:  # noqa: BLE001 — advisory; one failed fact must not sink the rest
            log.warning("mentor %s skipped: %s", name, exc)
            self.skipped.append(f"{name}: {type(exc).__name__}")

    # -- the agent's own calls ------------------------------------------------

    async def usage_by_op(self) -> None:
        self.usage = await self.store.op_counts()
        self.sessions = await self.store.named_sessions()

    async def shown_hints(self) -> None:
        self.facts["shown_codes"] = await self.store.shown_codes()

    async def session_shape(self) -> None:
        r = await self.store.session_openings()
        self.facts["sessions_with_id"] = r["sessions"]
        self.facts["pack_first_sessions"] = r["pack_first"]

    async def outcomes(self) -> None:
        self.facts.update(await self.store.outcomes())

    async def reliance(self) -> None:
        """What the agent said it relied on, and whether its reads answered: a
        chunk id credited is credit landing on a passage instead of the fact,
        and a key no live row answers is credit landing nowhere."""
        self.facts.update(await self.store.credited_keys())
        self.facts.update(await self.store.key_reads())

    async def hot_keys(self) -> None:
        """The counts of the hottest written and read key; neither key is kept."""
        hot = await self.store.hot_keys()
        self.facts["max_sets_one_key"] = hot["max_sets_one_key"]
        self.facts["max_gets_one_key"] = hot["max_gets_one_key"]
        self.facts["hot_keys_same"] = bool(hot["hot_set_key"]) and (
            hot["hot_set_key"] == hot["hot_get_key"]
        )
        # The hot read key's live value. A lease or a pointer is short; a long
        # row read in a loop is a memory recalled by key (a 1.8 KB finding
        # read 75× during a curation pass is not coordination state).
        if hot["hot_get_key"]:
            self.facts["hot_get_key_chars"] = await self.store.live_value_chars(hot["hot_get_key"])

    async def id_prefixes(self) -> None:
        """How many numbered writes share the most common prefix; the prefix is not kept."""
        self.facts["top_prefix_sets"] = (await self.store.top_id_prefix())["top_prefix_sets"]

    # -- the namespace --------------------------------------------------------

    async def namespace_ledger(self) -> None:
        r = await self.store.namespace_ledger()
        self.facts["ns_conflict_ops"] = r["conflict_ops"]
        self.facts["writers"] = r["writers"]

    async def namespace_rows(self) -> None:
        self.facts.update(await self.store.namespace_rows())

    async def documents(self) -> None:
        self.facts["documents"] = await self.store.live_documents()

    async def records(self) -> None:
        self.facts["records"] = await self.store.active_records()

    async def row_shapes(self) -> None:
        # Documents and checkpoints stored as memory rows: THIS agent's rows
        # (the hint goes to the writer, not to whoever asks).
        r = await self.store.row_shapes()
        self.facts["shape_oversized_values"] = r["oversized"]
        self.facts["shape_json_prefix_excerpts"] = r["json_prefix"]
        self.facts["shape_episodic_blobs"] = r["episodic_blobs"]

    async def code_access(self) -> None:
        """The indexed repos this agent may read — the plane is "available"
        only then. A code namespace is read through a grant
        or a token naming it; `org_readable` widens a standard entry to the
        whole org; `standard` alone is not a read right. The principals are
        the subjects the agent called under this week, and a service account
        inherits its creator's live grants (auth.context). Counted as
        DISTINCT repositories: nine release tiers of one repo are one repo."""
        if not self.code_entries:
            self.facts["repos"] = 0
            return
        subjects = await self.store.subjects()
        granted = await self.store.granted_namespaces(subjects) if subjects else set()
        readable = [c for c in self.code_entries if _readable_entry(c, self.namespace, granted)]
        names = list(dict.fromkeys(str(getattr(c, "repo", "")) for c in readable))
        self.facts["repos"] = len(names)
        self.facts["repo_entries"] = len(readable)
        self.facts["repo_names"] = names[:3]
        self.code_subjects = subjects
        self.code_namespaces = list(
            dict.fromkeys(str(getattr(c, "namespace", "")) for c in readable)
        )

    async def code_calls(self) -> None:
        """The `code.*` calls the model made over MCP in the code namespaces the agent may
        read, added to its usage: such a call fills in no agent, so the agent's rows do
        not hold it. A plugin hook's calls are not the model's and stay out."""
        if not (self.code_subjects and self.code_namespaces):
            return
        for op, n in (
            await self.store.code_calls(self.code_namespaces, self.code_subjects)
        ).items():
            self.usage[op] = self.usage.get(op, 0) + n

    def in_process_facts(self) -> None:
        # Indexed repos in the org (which of them this agent may read is
        # `code_access`, a ledger + grants read) and the tracker source registry.
        try:
            from server.code.domain.index.repos import configured_repos

            self.code_entries = [
                c for c in configured_repos() if str(getattr(c, "org", "")) == self.org
            ]
            self.facts["repos_total"] = len(self.code_entries)
        except Exception as exc:  # noqa: BLE001 — optional fact source: named in skipped
            self.skipped.append(f"{REPOS_FACT}: {type(exc).__name__}")
        try:
            from server.tracker.domain import sources

            eps = sources.endpoints()
            names = [n for n in sorted(eps) if sources.credential_configured(n)]
            self.facts["tracker_sources"] = names
        except Exception as exc:  # noqa: BLE001 — optional fact source: named in skipped
            self.skipped.append(f"tracker_sources: {type(exc).__name__}")


def _readable_entry(cfg: Any, namespace: str, granted: set[str]) -> bool:
    """authz's read rule for a code-plane entry, without a request: the
    namespace's own entry, a granted namespace, or an org-readable standard
    entry. A restricted entry is never org-readable, whatever the flag says."""
    entry_ns = str(getattr(cfg, "namespace", ""))
    if entry_ns == namespace or entry_ns in granted:
        return True
    restricted = str(getattr(cfg, "classification", "standard")) == "restricted"
    return bool(getattr(cfg, "org_readable", False)) and not restricted


async def _compute(org: str, namespace: str, agent: str, window_seconds: int) -> MentorProfile:
    rd = _Read(org, namespace, agent, window_seconds)
    rd.in_process_facts()
    for name in (
        "usage_by_op",
        "session_shape",
        "outcomes",
        "reliance",
        "hot_keys",
        "id_prefixes",
        "namespace_ledger",
        "namespace_rows",
        "documents",
        "records",
        "row_shapes",
        "code_access",
        "code_calls",
        "shown_hints",
    ):
        await rd.guarded(name, getattr(rd, name))
    hints = evaluate_rules(rd.usage, rd.sessions, rd.facts, agent=agent)
    return MentorProfile(
        org=org,
        namespace=namespace,
        agent=agent,
        window_seconds=int(window_seconds),
        usage=rd.usage,
        sessions=rd.sessions,
        facts=rd.facts,
        hints=tuple(hints),
        skipped=tuple(rd.skipped),
    )


async def mentor_profile(
    org: str,
    namespace: str,
    agent: str,
    *,
    window_seconds: int = WINDOW_SECONDS_DEFAULT,
) -> MentorProfile | None:
    """The cached profile for this agent and window; None when no profile is read
    (`profile_read_applies`), when the read failed, or while a failure is still
    remembered. Never raises."""
    if not profile_read_applies(org, namespace):
        return None
    ttl = _ttl()
    agent = str(agent or "-")
    identity = (str(org), str(namespace), agent)
    now = time.monotonic()
    hit = _cache.get((*identity, window_seconds))
    if hit is not None:
        return hit.profile
    try:
        profile: MentorProfile | None = await _compute(org, namespace, agent, window_seconds)
    except Exception as exc:  # noqa: BLE001 — advisory; the caller must not fail on it
        log.warning("mentor profile %s/%s/%s failed: %s", org, namespace, agent, exc)
        profile = None
    # A profile whose repository fact failed (the code registry unread, say) is short-lived.
    whole = profile is not None and not any(s.startswith(f"{REPOS_FACT}:") for s in profile.skipped)
    _cache_put(
        identity,
        ttl if whole else min(ttl, FAILURE_TTL_SECONDS),
        profile,
        window_seconds=window_seconds,
        started=now,
    )
    return profile


def warm_up_limit() -> int:
    """Warm-ups in flight at once in this process: an eighth of the pool (8 of the
    default 64), the share the code plane's lead lane takes; 8 when the pool is unbounded.
    A warm-up's reads run one after another and wait for a pool slot as a request's do, so
    this is also the most slots warm-ups hold or wait for."""
    size = int(settings.ch_pool_maxsize)
    return max(1, size // 8) if size > 0 else 8


def warm_profile(org: str, namespace: str, agent: str) -> None:
    """Start the read in the background when nothing is cached and fewer than
    `warm_up_limit()` are in flight; the next call or pack reads the result. A read that
    was not started caches nothing, so a later call of the identity starts it. Never
    blocks the caller."""
    global _not_started
    key = (str(org), str(namespace), str(agent or "-"))
    if (
        not profile_read_applies(org, namespace)
        or (*key, WINDOW_SECONDS_DEFAULT) in _cache
        or key in _inflight
    ):
        return
    if len(_inflight) >= warm_up_limit():
        _not_started += 1
        log.debug(
            "mentor warm-up not started (%d by this process): %d in flight",
            _not_started,
            len(_inflight),
        )
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await mentor_profile(org, namespace, agent)
        finally:
            _inflight.pop(key, None)

    _inflight[key] = create_deferred_task(_run())


async def _loop_key(evidence: dict[str, Any], reads: ProfileReads) -> str:
    """The key a brief names for a `coordination_loop` hint, under what the rule fires
    on: a read key only while its live value is short, a length read for that key."""
    key = coordination_key(evidence, await reads.hot_keys())
    if not key or fired_on_writes(evidence):
        return key
    return key if coordination_sized(await reads.live_value_chars(key)) else ""


async def named_keys(profile: MentorProfile) -> dict[str, dict[str, str]]:
    """What `mentor.brief` adds to the evidence of the two hints that are about one key
    or one key prefix, by hint code: read from the ledger for this brief, never kept."""
    reads = _profile_reads(profile.org, profile.namespace, profile.agent, profile.window_seconds)
    named: dict[str, dict[str, str]] = {}
    loop = profile.hint("coordination_loop")
    if loop is not None and (key := await _loop_key(loop.evidence, reads)):
        named["coordination_loop"] = {"key": key}
    if profile.hint("records_for_identities") is not None:
        top = await reads.top_id_prefix()
        if top["top_prefix"] and top["top_prefix_sets"] >= RECORDS_MIN_SAME_PREFIX:
            named["records_for_identities"] = {"top_prefix": top["top_prefix"]}
    return named


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


# Names each op in a hint as the caller's MCP listing does; the MCP transport sets
# it around a tool call, and over HTTP a hint reads as stored.
hint_namer: ContextVar[Callable[[str], str] | None] = ContextVar("loom_hint_namer", default=None)


def named_for_caller(text: str) -> str:
    namer = hint_namer.get()
    return namer(text) if namer else text


def render_pack_section(
    profile: MentorProfile | None, *, cap: int = PACK_CHARS, max_hints: int = PACK_MAX_HINTS
) -> str:
    """The `mentor` block of context.pack: up to `max_hints` hints, hard
    capped; "" when nothing fires. The tail names mentor.brief."""
    if profile is None or not profile.hints:
        return ""
    # Over MCP the section is rendered whole, so each op is marked once; a hint's
    # core-listing note is dropped, since the namer marks the op.
    namer = hint_namer.get()
    items = [
        f"{h.code}: {without_listing_note(h.text) if namer else h.text}"
        for h in profile.hints[:max_hints]
    ]
    # Each hint already names its op; the tail points at the evidence behind them.
    tail = "mentor.brief has the evidence"
    while True:
        body = "Loom mentor — " + " · ".join([*items, tail])
        if namer:
            body = namer(body)
        if len(body) <= cap or len(items) <= 1:
            break
        items.pop()
    return body[:cap]


def top_hint_line(org: str, namespace: str, agent: str) -> str:
    """One line for the MCP handshake when the profile is already cached
    (never a read on `initialize`); "" otherwise."""
    p = cached_profile(org, namespace, agent)
    if p is None or not p.hints:
        return ""
    h = p.hints[0]
    # the hint text comes last, so its note still ends the line
    return f"**Loom mentor:** `mentor.brief` has the evidence for `{h.code}`: {h.text}"


# ---------------------------------------------------------------------------
# Value and query shapes (the call's own text, never stored)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The per-call channel
# ---------------------------------------------------------------------------


def _max_per_session() -> int:
    return int(settings.mentor_max_hints_per_session)


def call_hint(
    op_name: str,
    arguments: dict[str, Any],
    result: Any,
    *,
    session_key: str,
    org: str,
    namespace: str,
    agent: str,
    user_id: str = "-",
) -> tuple[str, str] | None:
    """(code, text) for this successful call, or None. One hint per call,
    each code at most once per session, at most `mentor_max_hints_per_session`
    per session, a session's state held in the org and namespace of the call
    and for the user it is filed under (`user_id`, "-" for a call that names
    none); a profile hint at most once per agent per profile TTL, and only on
    a call about the agent's work. A call narrowed to one user or session
    (`request_narrowed`) is handed no profile: no profile hint, no profile fact
    for a per-call rule, and no profile read is started for it. Cheap: the
    call's own arguments and result, plus the cached profile — never a read.
    Never raises."""
    try:
        if not public_diagnostics():
            return None
        if not profile_read_applies(org, namespace):
            return None
        if agent in _SILENT_CALLERS or str(arguments.get("consumer") or "") in _SILENT_CALLERS:
            return None
        # The startup recall keeps only its rendered pack: a hint on it would be marked
        # shown and never reach the agent.
        if startup_recall():
            return None
        st = _session(org, namespace, user_id, session_key or f"{org}/{namespace}/{agent}")
        res = (
            result.model_dump()
            if hasattr(result, "model_dump")
            else (result if isinstance(result, dict) else {})
        )
        # A profile counts every user's calls under the agent: a narrowed call reads none.
        narrowed = request_narrowed()
        kept = None if narrowed else _kept(org, namespace, agent)
        profile = kept.profile if kept is not None else None
        said = kept.shown if kept is not None else set()
        if profile is None and not narrowed:
            warm_profile(org, namespace, agent)
        facts = profile.facts if profile is not None else {}
        candidate: tuple[str, str] | None = None
        for rule in CALL_RULES:
            candidate = rule(op_name, arguments, res, facts, st)
            if candidate is not None:
                break
        if candidate is None and profile is not None and op_name.startswith(_CARRIES_PROFILE_HINTS):
            for h in profile.hints:
                if h.code in st["shown"] or h.code in said:
                    continue
                if not op_name.startswith(_HINT_CARRIERS.get(h.code, _CARRIES_PROFILE_HINTS)):
                    continue
                candidate = (h.code, h.text)
                break
        if candidate is None:
            return None
        code, text = candidate
        if code in st["shown"] or st["count"] >= _max_per_session():
            return None
        st["shown"].add(code)
        st["count"] += 1
        if profile is not None and profile.hint(code) is not None:
            said.add(code)
        return code, clip_keeping_note(text)
    except Exception as exc:  # noqa: BLE001 — advice never fails a call
        log.debug("mentor call_hint failed for %s: %s", op_name, exc)
        return None


def session_key_for(mcp_session_id: str, arguments: dict[str, Any]) -> str:
    sid = str(mcp_session_id or arguments.get("session_id") or "")
    if sid and sid != "-":
        return sid
    return (
        f"{arguments.get('org', '')}/{arguments.get('namespace', '')}/{arguments.get('agent', '')}"
    )


__all__ = [
    "call_hint",
    "cached_profile",
    "mentor_profile",
    "hint_namer",
    "named_for_caller",
    "named_keys",
    "render_pack_section",
    "reset_cache",
    "session_key_for",
    "top_hint_line",
    "warm_profile",
]
