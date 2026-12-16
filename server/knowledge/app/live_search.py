"""Request-owned native search over the asker's connected registrations."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from server.auth.answer_tokens import is_answer_token
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.auth.session_protection import protected_for
from server.clients._checked_access import CheckedAccess
from server.core import request_tail, request_work
from server.core.ch import set_query_tag
from server.core.diagnostics import private_work
from server.knowledge.app import connected_accounts, live_provider_search, session_admission
from server.knowledge.domain.sources import MIRRORED_ACCESS, is_worker_source
from server.knowledge.store import sources as source_store
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.knowledge.domain.sources import KnowledgeSource


# Why a refused gate searched none of a request's named sources; '' when none refused.
Refusal = Literal["", "not_declared", "not_served"]


@dataclass(frozen=True, repr=False)
class Contribution:
    authority: connected_accounts.SourceAuthority
    hits: tuple[live_provider_search.LiveProviderHit, ...]
    # The `(namespace, name)` the request named the source by; None when it named none.
    named: tuple[str, str] | None = None


@dataclass(frozen=True)
class Outcome:
    """What happened to one source a request named, under the names it wrote."""

    namespace: str
    name: str
    status: str
    hits: int = 0
    reason: str = ""


@dataclass(repr=False)
class LiveResult:
    contributions: tuple[Contribution, ...]
    deadline: float
    # One per named source, in the request's order; None when the request named none.
    outcomes: tuple[Outcome, ...] | None = None
    reason: Refusal = ""
    _checked: bool = False

    @property
    def hits(self) -> tuple[live_provider_search.LiveProviderHit, ...]:
        return tuple(hit for part in self.contributions for hit in part.hits)

    async def check(self) -> None:
        """Renew the original account/source and each selected remote membership."""
        self._checked = False
        with private_work():
            async with asyncio.timeout_at(self.deadline):
                for part in self.contributions:

                    async def verify(access: CheckedAccess, part: Contribution = part) -> None:
                        for hit in part.hits:
                            if not await live_provider_search.revalidate(
                                part.authority.source, access, hit, deadline=self.deadline
                            ):
                                raise RuntimeError("Live search unavailable")

                    await part.authority.run(verify)
                self._checked = True

    def fresh(self) -> bool:
        return self._checked and time.monotonic() < self.deadline

    def drop(self, *, late: bool) -> None:
        """Serve no hit. `late` (the deadline passed): every source that answered or was
        left unasked reads `cut_off` with `time`. Otherwise every source that answered
        reads `unavailable`. Any other outcome keeps its word."""
        self.contributions = ()
        self.outcomes = tuple(
            Outcome(o.namespace, o.name, "cut_off", reason="time")
            if late and o.status in ("searched", "cut_off")
            else Outcome(o.namespace, o.name, "unavailable")
            if not late and o.status == "searched"
            else o
            for o in self.outcomes or ()
        )


@dataclass
class _Named:
    """The sources a request named and the outcomes settled so far, by position."""

    names: Sequence[tuple[str, str]]
    settled: dict[int, Outcome] = field(default_factory=dict)

    def settle(self, at: int, status: str, *, hits: int = 0, reason: str = "") -> None:
        namespace, name = self.names[at]
        self.settled[at] = Outcome(namespace, name, status, hits, reason)

    def outcomes(self, rest: str, reason: str = "") -> tuple[Outcome, ...]:
        """Every name's outcome in the request's order, an unsettled one as `rest`."""
        return tuple(
            self.settled.get(at) or Outcome(namespace, name, rest, reason=reason)
            for at, (namespace, name) in enumerate(self.names)
        )


def _expired(deadline: float) -> bool:
    return time.monotonic() >= deadline


def _refusal(auth: AuthInfo | None, org: str, query: str) -> Refusal:
    """Why this request gets no live search: `not_served` when the deployment, the token
    or the request cannot carry one, `not_declared` when only the client's session
    protection declaration is missing, '' when nothing refuses."""
    if (
        auth is None
        or auth.org != org
        or not settings.auth_actually_required()
        or not settings.knowledge_mirrored_sources_enabled
        or (is_answer_token(auth) and not auth.answer_mirrors)
        or not request_tail.required_active()
        or len(query) > 1000
    ):
        return "not_served"
    if protected_for(auth):
        return ""
    # A request with no bag to mark is not served, declared or not.
    return "not_declared" if request_work.bound() else "not_served"


def _skip(source: KnowledgeSource, subject: str) -> str:
    """Why the caller's live search leaves `source` out; '' for one it searches."""
    if not source.active or source.credential_mode != "connected":
        return "inactive"
    if source.owner_subject != subject:
        return "owner"
    if source.access != MIRRORED_ACCESS or not (
        source.kind in ("gdrive", "notion")
        or (source.kind == "linear" and live_provider_search.linear_projects(source))
    ):
        return "kind"
    return ""


async def _ask(
    org: str,
    source: KnowledgeSource,
    query: str,
    *,
    top_k: int,
    deadline: float,
    search_deadline: float | None = None,
) -> Contribution | None:
    """The source's native answer of at most `top_k` hits; None when its registration
    changed under the read."""
    authority = await connected_accounts.resolve(
        org,
        source.namespace,
        source.name,
        deadline=deadline,
        expected_source_id=source.source_id,
    )
    if authority.source != source:
        return None  # a changed registration cannot widen the discovered corpus

    async def native(access: CheckedAccess) -> list[live_provider_search.LiveProviderHit]:
        return await live_provider_search.search(
            authority.source,
            access,
            query,
            top_k=top_k,
            deadline=deadline if search_deadline is None else search_deadline,
        )

    return Contribution(authority, tuple(await authority.run(native))[:top_k])


async def search(
    org: str,
    namespaces: list[str],
    query: str,
    *,
    top_k: int,
    selection: Sequence[tuple[str, str]] | None = None,
) -> LiveResult | None:
    """Unavailable private work contributes no section and exposes no error detail.

    With a `selection` of `(namespace, name)` the sources searched are the ones it
    names, in its order, and the answer is never None: it carries one outcome per name."""
    auth = current_auth()
    refusal = _refusal(auth, org, query)
    if not refusal and not request_work.mark_mirrored():
        refusal = "not_served"
    deadline = time.monotonic() + settings.knowledge_live_search_timeout_s
    if selection is not None:
        named = _Named(selection)
        if refusal or auth is None:
            return LiveResult((), deadline, named.outcomes("unavailable"), refusal)
        set_query_tag("knowledge.search.live")
        with private_work():
            return await _search_named(auth, org, namespaces, query, top_k, named, deadline)
    if refusal:
        return None
    set_query_tag("search.query.live")
    with private_work():
        try:
            async with asyncio.timeout_at(deadline):
                actual_org, subject = await connected_accounts.own_subject(auth)
                if actual_org != org:
                    return None
                sources = await source_store.connected_sources(org, subject)
                selected = [
                    source
                    for source in sources
                    if source.namespace in namespaces and not _skip(source, subject)
                ][: settings.knowledge_live_search_max_sources]
                if not selected:
                    return None
                # Real opt-in work activates the same durable protection as mirrored sources.
                await session_admission.require(auth)
            # Reserve time to revalidate hits after the provider search ends.
            search_deadline = (time.monotonic() + deadline) / 2
            contributions: list[Contribution] = []
            remaining = min(top_k, settings.knowledge_live_search_max_hits)
            for i, source in enumerate(selected):
                if remaining <= 0 or time.monotonic() >= search_deadline:
                    break
                sources_left = len(selected) - i
                quota = (remaining + sources_left - 1) // sources_left
                search_timeout = asyncio.timeout_at(search_deadline)
                try:
                    async with search_timeout:
                        part = await _ask(
                            org,
                            source,
                            query,
                            top_k=quota,
                            deadline=deadline,
                            search_deadline=search_deadline,
                        )
                except TimeoutError:
                    if not search_timeout.expired():
                        raise
                    degradations.partial("knowledge", "live_results_dropped")
                    break
                if part is not None and part.hits:
                    contributions.append(part)
                    remaining -= len(part.hits)
            return LiveResult(tuple(contributions), deadline) if contributions else None
        except Exception:  # noqa: BLE001 — optional private search never exposes account/provider detail
            degradations.partial("knowledge", "live_results_dropped")
            return None


async def _own_sources(auth: AuthInfo, org: str) -> tuple[str, list[KnowledgeSource]] | None:
    """The caller's canonical subject and connected registrations, once the session is
    admitted; None for a subject of another org."""
    actual_org, subject = await connected_accounts.own_subject(auth)
    if actual_org != org:
        return None
    sources = await source_store.connected_sources(org, subject)
    # Real opt-in work activates the same durable protection as mirrored sources.
    await session_admission.require(auth)
    return subject, sources


async def _search_named(
    auth: AuthInfo,
    org: str,
    namespaces: list[str],
    query: str,
    top_k: int,
    named: _Named,
    deadline: float,
) -> LiveResult:
    """The named sources' answers under one hit budget and one deadline. A source that
    fails before the deadline is `unavailable` and the next is asked; the deadline
    leaves no hit."""
    contributions: list[Contribution] = []
    try:
        async with asyncio.timeout_at(deadline):
            try:
                own = await _own_sources(auth, org)
            except Exception:  # noqa: BLE001 — a failed shared read exposes no account detail
                if _expired(deadline):
                    raise TimeoutError from None
                degradations.partial("knowledge", "live_results_dropped")
                own = None
            if own is None:
                return LiveResult((), deadline, named.outcomes("unavailable"))
            remaining = min(top_k, settings.knowledge_live_search_max_hits)
            for at, source in await _classify(named, auth, namespaces, own, deadline):
                if not remaining:
                    named.settle(at, "cut_off", reason="hits")
                    continue
                try:
                    part = await _ask(org, source, query, top_k=remaining, deadline=deadline)
                except Exception:  # noqa: BLE001 — one source's failure exposes no detail and stops no other
                    if _expired(deadline):
                        raise TimeoutError from None
                    degradations.partial("knowledge", "live_results_dropped")
                    part = None
                if part is None:
                    named.settle(at, "unavailable")
                    continue
                named.settle(at, "searched", hits=len(part.hits))
                if part.hits:
                    contributions.append(replace(part, named=named.names[at]))
                    remaining -= len(part.hits)
    except TimeoutError:
        degradations.partial("knowledge", "live_results_dropped")
        result = LiveResult((), deadline, named.outcomes("cut_off", "time"))
        result.drop(late=True)
        return result
    return LiveResult(tuple(contributions), deadline, named.outcomes("unavailable"))


async def _classify(
    named: _Named,
    auth: AuthInfo,
    namespaces: list[str],
    own: tuple[str, list[KnowledgeSource]],
    deadline: float,
) -> list[tuple[int, KnowledgeSource]]:
    """Settle every name the caller's search leaves out, before any provider is asked,
    and return the rest with their positions, in the request's order. A name in a
    namespace the request does not read is `not_found`, as a name no source has."""
    subject, sources = own
    mine = {(source.namespace, source.name): source for source in sources}
    asked: list[tuple[int, KnowledgeSource]] = []
    for at, (written, name) in enumerate(named.names):
        try:
            namespace = personal_namespace(auth, auth.org, written)
        except ValueError:
            namespace = ""  # a name no request reads
        if namespace not in namespaces:
            named.settle(at, "not_found")
            continue
        source = mine.get((namespace, name))
        if source is None:
            status, reason = await _unlisted(auth.org, namespace, name, subject, deadline)
            named.settle(at, status, reason=reason)
            continue
        reason = _skip(source, subject)
        if not reason and len(asked) >= settings.knowledge_live_search_max_sources:
            reason = "limit"
        if reason:
            named.settle(at, "skipped", reason=reason)
        else:
            asked.append((at, source))
    return asked


async def _unlisted(
    org: str, namespace: str, name: str, subject: str, deadline: float
) -> tuple[str, str]:
    """The status and reason of a name that is not among the caller's connected
    registrations, in a namespace the request reads: no active source is `not_found`,
    another person's connection is skipped with `owner`, any other source with `kind`."""
    try:
        source = await source_store.get_source(org, namespace, name)
    except Exception:  # noqa: BLE001 — a failed point read exposes no detail and stops no other name
        if _expired(deadline):
            raise TimeoutError from None
        degradations.partial("knowledge", "live_results_dropped")
        return "unavailable", ""
    if source is None:
        return "not_found", ""
    if is_worker_source(source) or source.credential_mode != "connected":
        return "skipped", "kind"
    if source.owner_subject != subject:
        return "skipped", "owner"
    return "unavailable", ""  # the caller's own, registered after the registry was read


async def publish(result: LiveResult | None) -> LiveResult | None:
    """Only selected, current contributions retain a final-response obligation. A result
    with outcomes is always returned: one whose hits cannot be confirmed serves none."""
    if result is None:
        return None
    if result.outcomes is not None and not result.contributions:
        return result
    with private_work():
        try:
            await result.check()
            kept = result.fresh() and request_tail.retain_publication(
                result, result.check, result.fresh
            )
        except Exception:  # noqa: BLE001 — expired or revoked live results leave indexed search intact
            degradations.partial("knowledge", "live_results_dropped")
            kept = False
        if kept:
            return result
        if result.outcomes is None:
            return None
        result.drop(late=_expired(result.deadline))
        return result
