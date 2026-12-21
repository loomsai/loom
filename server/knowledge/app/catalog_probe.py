"""A card's examples run as a plain reader of its source's namespace, and the fields its
source's last complete listing provided (docs/features/knowledge.md, Card examples and
field checks).

An example is a question, the facet tags it filters by and the fields it relies on. The
probe runs the examples the card shows (`catalog_admin.shown_examples`), so each result
indexes the list a reader sees. It searches the source's own copies for each, within
PROBE_EXAMPLE_TIMEOUT_S, as PROBE_SUBJECT: a viewer of the namespace alone and of no group,
so it finds what any reader of the namespace finds and nothing a mirrored source's access
lists keep to their readers. Called past the transport, it passes the namespace's gate
itself first: a collection or a restricted namespace admits only through grants, which
that viewer holds none of, so there every example is `unknown`. A hit answers an example as
a search judges one (`knowledge_search.answered`). An example that finds nothing flags the
card. One the probe could not run, or whose search found nothing while it noted a part it
could not read (`degraded`), is `unknown` and flags nothing, so an outage of the embedder
or of the mirror's evidence flags no card. A failed check of a mirror's candidates is
noted nowhere, as for any reader, so that it says nothing of what matched; the example is
`no_hit`. The probe runs when the examples change (`start`, after the card write) and every
CARD_PROBE_INTERVAL_S from the catalogue leg's probe lane (`due`), and writes one `probe`
row in the source's namespace.

When a full listing of a source shown to every reader of its namespace completes,
`record_fields` reads, beside the caller, the fields its live copies carry, which after
that listing are the copies of what it listed, and keeps them in a `fields` row. A field
an example relies on that the row does not hold is missing, which flags the card from the
end of that listing. An incremental turn reads only what changed, so it changes no
verdict, and a field that a few copies carry is never flagged by one. A mirrored source's
fields are never read: they would come from its mirror, which nothing leaves.

Nothing is written until every live replica runs the stats table's migration
(`catalog_stats.require_stats_fleet`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import ValidationError as ModelError

from server.auth.authz import check_authorized
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.background import create_deferred_task, detached_task, register_deferred_task
from server.core.ch import query_tag, sequential_reads
from server.core.datetimes import as_aware_utc, naive_utc_now_ms
from server.core.errors import error_kind
from server.knowledge.api.models_catalog import ExampleResult
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import catalog_admin, catalog_stats, catalog_tags, knowledge_search
from server.knowledge.domain.catalog_card import (
    CardExample,
    failing,
    is_field,
    missing,
    named_fields,
    probe_line,
)
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    KnowledgeSource,
    json_object,
    source_tag,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import Clocked, stat_row
from server.llm import customer
from server.observability import degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

ROUTE = "knowledge.catalog.probe"
FIELDS_ROUTE = "knowledge.catalog.fields"
CARD_PROBE_INTERVAL_S = 86_400  # not a setting: a card's examples run daily, and on a change
PROBE_EXAMPLE_TIMEOUT_S = 20  # not a setting: one example's search bound
PROBE_SUBJECT = "worker:catalog-probe"
# An example's `reason` when its search found nothing and noted a part it could not read.
PARTIAL = "partial"


@dataclass(frozen=True, slots=True)
class Probe:
    """A probe row's body: the examples it ran (their digest), each one's outcome, the
    fields missing then and whether it flags the card."""

    examples_sha256: str
    results: tuple[ExampleResult, ...]
    missing_fields: tuple[str, ...]
    failing: bool

    def body(self) -> str:
        return json.dumps(
            {
                "examples_sha256": self.examples_sha256,
                "examples": [r.model_dump() for r in self.results],
                "missing_fields": list(self.missing_fields),
                "failing": self.failing,
            },
            separators=(",", ":"),
        )

    def line(self) -> str:
        return probe_line([r.outcome for r in self.results], self.missing_fields)


def examples_sha256(examples: Sequence[CardExample]) -> str:
    """The digest of the examples a probe runs, which its row names: a row made for other
    examples, or for a list the lint has since cut, is due again. Each example is hashed
    without the fields it leaves at their default, so a field a later build adds with a
    default changes no digest of an example that leaves it unset, and a probe row either
    build wrote stays current on both."""
    dumped = [e.model_dump(mode="json", exclude_defaults=True) for e in examples]
    text = json.dumps(dumped, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def parse_probe(body: str) -> Probe | None:
    """The probe a row's body holds; None for one this build cannot read."""
    found = json_object(body)
    try:
        results = tuple(ExampleResult(**r) for r in found.get("examples") or ())
        missing_fields = tuple(str(f) for f in found.get("missing_fields") or ())
    except (ModelError, TypeError):
        return None
    return Probe(
        str(found.get("examples_sha256") or ""),
        results,
        missing_fields,
        bool(found.get("failing")),
    )


def parse_seen(body: str) -> list[str] | None:
    """The fields a `fields` row holds; None for a row that holds none it could read whole
    (a read past `catalog_store.FIELDS_READ_MAX`), which flags nothing."""
    seen = json_object(body).get("seen")
    return [str(f) for f in seen] if isinstance(seen, list) else None


def due(raw: str, newest: Clocked | None, now: datetime) -> bool:
    """Whether a card's examples (`raw`, as stored) are run now, its newest probe row being
    `newest`: a card that shows examples whose row is missing, was made for other examples,
    or is CARD_PROBE_INTERVAL_S old; a card that shows none whose row still flags it, which
    the run clears."""
    probe = parse_probe(newest[1]) if newest else None
    examples = catalog_admin.shown_examples(raw)
    if not examples:
        return probe is not None and probe.failing
    if newest is None or probe is None or probe.examples_sha256 != examples_sha256(examples):
        return True
    return now - as_aware_utc(newest[0]) >= timedelta(seconds=CARD_PROBE_INTERVAL_S)


def viewer(src: KnowledgeSource) -> AuthInfo:
    """The principal a probe searches as: viewer of the source's namespace alone, in no
    group, its role pinned so no grant raises it."""
    return AuthInfo(
        subject=PROBE_SUBJECT,
        org=src.org,
        namespaces=(src.namespace,),
        roles=(Role.VIEWER,),
        ns_roles=((src.namespace, Role.VIEWER.name.lower()),),
        is_service_account=True,
        issued_at=int(time.time()),
    )


async def _write(src: KnowledgeSource, probe: Probe) -> None:
    row = stat_row(
        src.org,
        src.namespace,
        src.source_id,
        home_namespace=src.namespace,
        source_name=src.name,
        kind="probe",
        computed_at=naive_utc_now_ms(),
        body=probe.body(),
    )
    await catalog_store.write_stats([row])


async def _card_examples(src: KnowledgeSource) -> str:
    """The card's stored examples, '[]' for a source with no card."""
    key = (src.name, src.source_id)
    card = (await catalog_store.read_shown_cards(src.org, src.namespace, [key])).get(key)
    return str((card or {}).get("examples") or "[]")


async def _seen(src: KnowledgeSource) -> list[str] | None:
    """The fields the source's last complete listing provided; None before one was read,
    and for a mirrored source."""
    if src.access != NAMESPACE_ACCESS:
        return None
    rows = await catalog_store.newest_of(src.org, src.namespace, [src.source_id], ("fields",))
    newest = rows.get((src.source_id, "fields"))
    return parse_seen(newest[1]) if newest else None


def _unknown(i: int, reason: str) -> ExampleResult:
    """Example `i`, which the probe could not judge, noted as such."""
    degradations.partial("catalog_probe", "example_unknown", reason)
    return ExampleResult(example=i, outcome="unknown", reason=reason)


async def _one(src: KnowledgeSource, i: int, example: CardExample) -> ExampleResult:
    """One example searched over the source's copies that carry its tags, with no
    reranker: whether a hit answers it (`knowledge_search.answered`), so a question
    nothing holds finds nothing however near its nearest copy ranks. A search that found
    nothing while it noted a part it could not read, such as a mirror's unread evidence,
    proves nothing: `unknown`."""
    try:
        with degradations.scoped():
            async with asyncio.timeout(PROBE_EXAMPLE_TIMEOUT_S):
                out = await knowledge_search.handle_knowledge_search(
                    KnowledgeSearchInput(
                        org=src.org,
                        namespace=src.namespace,
                        query=example.query,
                        tags=[source_tag(src.name), *example.tags],
                        tags_every=True,
                        namespace_scope="this",
                        rerank="none",
                    )
                )
            partial = bool(degradations.current())
    except Exception as e:  # noqa: BLE001 — an example that cannot run flags nothing; the next probe runs it
        return _unknown(i, error_kind(e))
    if knowledge_search.answered(out.results):
        return ExampleResult(example=i, outcome="ok")
    return _unknown(i, PARTIAL) if partial else ExampleResult(example=i, outcome="no_hit")


async def _results(src: KnowledgeSource, examples: Sequence[CardExample]) -> list[ExampleResult]:
    """Each example run in turn as the probe's viewer, whose principal is gone again
    afterwards, however the run ends. That viewer passes the namespace's gate first, as a
    request's principal does at the transport: where it may not read, each example is
    `unknown` and none is searched."""
    if not examples:
        return []
    auth = viewer(src)
    token = current_auth_var.set(auth)
    try:
        try:
            await check_authorized(auth, Role.VIEWER, src.org, src.namespace)
        except Exception as e:  # noqa: BLE001 — a namespace no plain reader reads flags nothing
            return [_unknown(i, error_kind(e)) for i in range(len(examples))]
        return [await _one(src, i, e) for i, e in enumerate(examples)]
    finally:
        current_auth_var.reset(token)


async def run(src: KnowledgeSource) -> Probe | None:
    """The card's examples run now and its probe row written, with the fields missing from
    the last complete listing; a card with none writes a row that flags nothing. None,
    with nothing written, until every live replica runs the stats table's migration."""
    with query_tag(ROUTE), customer.for_org(src.org, namespace=src.namespace):
        if not await catalog_stats.require_stats_fleet():
            return None
        # A run starts right after the card write or the fields row it reads.
        with sequential_reads():
            examples = catalog_admin.shown_examples(await _card_examples(src))
            seen = await _seen(src) if examples else None
        results = await _results(src, examples)
        absent = missing(named_fields(examples), seen)
        probe = Probe(
            examples_sha256(examples),
            tuple(results),
            tuple(absent),
            failing((r.outcome for r in results), absent),
        )
        await _write(src, probe)
    if results:
        no_hit = sum(r.outcome == "no_hit" for r in results)
        log.info("card probe: %d of %d examples found nothing", no_hit, len(results))
    return probe


async def _run_noted(src: KnowledgeSource) -> None:
    # A work bag of its own, as a worker pass binds: a search marks the bag of a read
    # that may reach a mirror, and one without a bag serves no mirror.
    request_work.begin()
    try:
        await run(src)
    except Exception as e:  # noqa: BLE001 — the catalogue leg runs a probe that wrote nothing at its next pass
        log.warning("card probe: not run after a change: %s", error_kind(e))


def start(src: KnowledgeSource) -> None:
    """The card's examples run now, beside the call that changed them, which does not wait;
    one that fails is run again by the catalogue leg, its examples having no row. The run
    belongs to no request: the caller's tail closes with its answer, and its marks are its
    own."""
    register_deferred_task(detached_task(_run_noted(src), name="catalog-probe"))


def record_fields(src: KnowledgeSource, *, read: int) -> asyncio.Task[None] | None:
    """After a full listing of `src` that completed having read `read` documents: the
    fields its live copies carry, read beside the caller, which does not wait, and kept in
    a `fields` row; then its card's examples run again when that last probe flags the card
    or the fields now missing changed, so a card flagged before its source's first listing
    is cleared once that listing ends. The task that reads them; None, with nothing read,
    for a mirrored source or an empty listing. A failure changes nothing: the next complete
    listing reads them."""
    if src.access != NAMESPACE_ACCESS or read <= 0:
        return None
    return create_deferred_task(_fields_noted(src), name="catalog-fields")


async def _fields_noted(src: KnowledgeSource) -> None:
    try:
        with query_tag(FIELDS_ROUTE):
            await _record_fields(src)
    except Exception as e:  # noqa: BLE001 — the listing's record stands; the next complete one reads the fields again
        log.warning("card fields: not read after a complete listing: %s", error_kind(e))


async def _record_fields(src: KnowledgeSource) -> None:
    owner = catalog_tags.source_owner(src)
    if owner is None or not await catalog_stats.require_stats_fleet():
        return
    namespace, tag = owner.copies
    with sequential_reads():  # the listing's last copies were written just before
        prefixes = await catalog_store.copy_fields(src.org, namespace, tag=tag, actor=owner.actor)
    seen = (
        sorted(p for p in prefixes if is_field(p))
        if len(prefixes) <= catalog_store.FIELDS_READ_MAX
        else None
    )
    row = stat_row(
        src.org,
        src.namespace,
        src.source_id,
        home_namespace=src.namespace,
        source_name=src.name,
        kind="fields",
        computed_at=naive_utc_now_ms(),
        body=json.dumps({"seen": seen}, separators=(",", ":")),
    )
    await catalog_store.write_stats([row])
    rows = await catalog_store.newest_of(src.org, src.namespace, [src.source_id], ("probe",))
    newest = rows.get((src.source_id, "probe"))
    probe = parse_probe(newest[1]) if newest else None
    if probe is None:
        return  # no probe ran yet: the catalogue leg runs the first
    shown = catalog_admin.shown_examples(await _card_examples(src))
    absent = tuple(missing(named_fields(shown), seen))
    if probe.failing or absent != probe.missing_fields:
        start(src)
