"""`knowledge.access.explain`: why a person can or cannot read one item of a namespace, as
reason codes only (docs/architecture/access-lists.md, Explaining access).

The item is the namespace's own document at the address, and each copy its mirrored
sources keep of it in the namespace's mirror. Which copies the caller may explain is
decided from the registry before any document row is read: a namespace admin's are those
of the sources no person owns, a platform admin's every source's, so a personal copy costs
the same reads, and gets the same answer, as a missing item. The person reads the
namespace through a grant, their personal namespace, or the org admin or platform admin
role a sign-in of theirs carries. Each copy is judged with the rule a read admits it by
(`access_list.allows`): the person's verified identity, the list's canonical owner, the
source's freshness bound and its group evidence; an admitted copy that search and listing
leave out for the person (`access_list.discoverable`) is named so. A copy every read leaves
out (`copy_freshness.withheld`) admits nobody and is named so: its source went unverified
past the bound, or a switch to mirrored access left it in the namespace to be retired. The
answer never holds a title, a text, a name or a count, and nothing is written. A read that
fails refuses 503, never a code it did not establish."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.auth import authz, fail_closed, sharing
from server.auth.aliases import canonical_subject
from server.auth.context import current_auth
from server.auth.directory import directory
from server.auth.login import platform_roles
from server.auth.reader_identity import ReaderIdentity, resolve_reader
from server.core import org_admins, pg
from server.core.cell import ORG_FREE
from server.core.ch import decision_reads, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.naming import is_mirror_name
from server.core.principals import USER, personal_name, principal_id
from server.knowledge.api.models_access_explain import (
    KnowledgeAccessExplainInput,
    KnowledgeAccessExplainOutput,
)
from server.knowledge.app import copy_freshness, source_access
from server.knowledge.domain import access_list
from server.knowledge.domain.access_explain import (
    ACCESS_CODES,
    AccessCode,
    is_person,
    list_reasons,
)
from server.knowledge.domain.access_list import AccessList, from_json
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_bound_s,
    decode_assigned_source,
)
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store import source_access as store
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from server.settings import settings

_UNREAD = (
    "The grants, roles, access lists, memberships or source verification times that decide "
    "this answer could not be read; resend the call."
)
# Whom no list entry names: only a list open to anyone admits them.
_NOBODY = ReaderIdentity("", frozenset(), frozenset())

Pair = tuple[str, str]


@dataclass(frozen=True)
class _Copy:
    """A copy the caller may explain: its source's registry row, the namespace's mirror and
    the copy's address there."""

    source: dict[str, Any]
    mirror: str
    uri: str

    @property
    def pair(self) -> Pair:
        return self.mirror, self.uri

    @property
    def key(self) -> Pair:
        """(mirror, source id): what the source's listing and memberships are kept by."""
        return self.mirror, self.source["source_id"]

    @property
    def assigned(self) -> bool:
        """A source assigned to a worker subject: each copy carries its own list's read
        time, and no listing or membership is read for it."""
        row = self.source
        return row["credential_mode"] == "worker" and bool(row.get("worker_subject"))

    def closed_to(self, subject: str) -> bool:
        """Whether this is a copy a worker keeps for its owner and `subject` is someone
        else: a read admits it to its owner alone, whatever its list names."""
        row = self.source
        return (
            row["credential_mode"] == "worker"
            and not row.get("worker_subject")
            and row.get("owner_subject") != subject
        )


@dataclass(frozen=True)
class _Person:
    # The subject grants are kept under: the login handle, else the principal as given.
    subject: str
    reader: ReaderIdentity
    # False for a bot, an agent or a group, whom no list entry names.
    named: bool = True


async def handle_knowledge_access_explain(
    input: KnowledgeAccessExplainInput,
) -> KnowledgeAccessExplainOutput:
    auth = current_auth()
    # With sign-in off the gate admits every caller as an admin of every namespace.
    every_source = auth is None or authz.is_platform_admin(auth)
    fail_closed.reset()
    try:
        # Decision statements: a read served from a stale cache would answer a code the
        # evidence no longer holds.
        with private_work(), sequential_reads(), decision_reads():
            answer = await _explain(
                input.org, input.namespace, input.item, input.principal, every_source=every_source
            )
    except LoomServerError:
        raise
    except Exception as e:  # unread grant, role, list, membership, stamp or directory: no code
        raise BackendUnavailableError(_UNREAD) from e
    if fail_closed.unreadable():
        # A grant read failed and was read as none: never answer `no_namespace_grant` on it.
        raise BackendUnavailableError(_UNREAD)
    return answer


async def _explain(
    org: str, namespace: str, item: str, principal: str, *, every_source: bool
) -> KnowledgeAccessExplainOutput:
    copies = await _copies(org, namespace, item, every_source=every_source)
    docs = await _live(org, [(namespace, item), *(c.pair for c in copies)])
    if not docs:
        return KnowledgeAccessExplainOutput(reads=False, codes=["item_not_found"])
    withheld = await _withheld(org, docs)
    served = docs.keys() - withheld
    held = [c for c in copies if c.pair in served]
    own = (namespace, item) in served
    person = await _person(org, principal)
    if person is None:
        return KnowledgeAccessExplainOutput(reads=False, codes=["identity_ambiguous"])
    admitted = await _admitted(org, namespace, person, every_source=every_source)
    codes: set[AccessCode] = {admitted or "no_namespace_grant"}
    if withheld:
        codes.add("copy_withheld")
    listed = False
    if held:
        if not person.named:
            codes.add("not_a_person")
        for reads, why in await _judged(org, held, docs, person.reader):
            listed |= reads
            codes.update(why)
    return KnowledgeAccessExplainOutput(
        reads=admitted is not None and (own or listed),
        codes=sorted(codes, key=ACCESS_CODES.index),
    )


async def _copies(org: str, namespace: str, item: str, *, every_source: bool) -> list[_Copy]:
    """Where the namespace's active mirrored sources would keep a copy of `item`, from
    the registry alone: every source's for a platform admin, else only those no person
    owns. No copy while the namespace has no single live mirror, which no read binds."""
    sources = [
        row
        for row in await store.active_sources(
            org, [namespace], workers=settings.knowledge_source_worker_copies_enabled
        )
        if every_source or not row.get("owner_subject")
    ]
    if not sources:
        return []
    mirrors = await mirrors_repo.mirrors_of(org, [namespace], live_only=True)
    own = [m for m, ns in mirrors.items() if ns == namespace and is_mirror_name(m)]
    if len(own) != 1:
        return []
    return [_Copy(row, own[0], mirror_uri(item, row["source_id"])) for row in sources]


async def _live(org: str, pairs: list[Pair]) -> dict[Pair, dict[str, Any]]:
    """The live document row at each (namespace, address) of `pairs`: under the Postgres
    authority a head that serves its own revision, else a row not superseded."""
    wanted = set(pairs)
    if pg.enabled():
        return {
            pair: head.row
            for pair, head in (await store.heads(org, pairs)).items()
            if not head.serving.deleted
            and head.row.get("revision") == head.serving.revision
            and head.row.get("superseded_at") is None
        }
    return {
        (row["namespace"], row["source_uri"]): row
        for row in await store.metadata(org, pairs)
        if row.get("superseded_at") is None and (row["namespace"], row["source_uri"]) in wanted
    }


async def _withheld(org: str, docs: dict[Pair, dict[str, Any]]) -> set[Pair]:
    """The pairs of `docs` every read leaves out: a copy address of a source whose stamp
    is past the bound, judged at the (namespace, address) that stores it as a read judges
    it, with one call for all the namespaces that hold a copy address
    (`copy_freshness.withheld_at`). A mirror holds no stamp (`copy_freshness.stamps`), so
    a mirrored copy is judged by its own list alone. Stamps that cannot be read raise
    `StampsUnread`, answered 503: a read leaves those copies out too, but an unread stamp
    is no evidence that the source went unverified."""
    held = await copy_freshness.withheld_at(org, docs, refuse_unread=True)
    return {pair for pair in docs if held.hides(*pair)}


async def _person(org: str, principal: str) -> _Person | None:
    """The person `principal` names, with the verified identity a list entry matches; None
    when the address ties to more than one account and so names no one person."""
    if not is_person(principal):
        return _Person(principal, _NOBODY, named=False)
    reader = await resolve_reader(org, principal)
    return None if reader is None else _Person(reader.subject, reader)


async def _admitted(
    org: str, namespace: str, person: _Person, *, every_source: bool
) -> AccessCode | None:
    """What gives the person viewer on `namespace`, as the gate (`authz.check_authorized`)
    admits a sign-in of theirs; None when nothing does. A shared collection opens to its
    grants and to a platform admin (`sharing.check`). A restricted namespace, while
    restricted reads are served, opens to a direct grant, never a service account's
    creator's, and to a platform admin where it is a configured repository
    (`authz._check_restricted`). Any other opens to a grant, a platform admin, and an org
    admin unless it is a repository (`authz._platform_covers`). Not counted: a configured
    repository the deployment opens to the whole org, and a role an identity provider's
    group gives at sign-in, which is stored nowhere. A read that fails raises, or is noted
    (`fail_closed`)."""
    collection = sharing.is_collection(namespace)
    restricted = not collection and await directory().is_restricted(org, namespace)
    if restricted and not settings.restricted_serve:
        return None
    if await _granted(org, namespace, person.subject, direct=restricted):
        return "namespace_grant"
    if not person.named or org in ORG_FREE:
        return None
    if _platform_admin(person.reader, every_source=every_source):
        if restricted and directory().code_entry(org, namespace) is None:
            return None
        return "platform_admin"
    if collection or restricted or not await _org_admin(org, person.subject):
        return None
    repository = await directory().is_repository(org, namespace, self_service_off_too=True)
    return None if repository else "org_admin"


async def _granted(org: str, namespace: str, subject: str, *, direct: bool) -> bool:
    """Whether `namespace` is `subject`'s own personal collection, or a grant gives them
    viewer on it: with `direct`, one held under their own spellings alone. A grant read
    that fails is noted (`fail_closed`), never read as none."""
    if principal_id(subject, USER) and namespace == personal_name(org, subject):
        return True
    read = authz.grant_role_for if direct else authz.subject_grant_role
    role = await read(org, namespace, subject)
    return role is not None and role >= Role.VIEWER


async def _org_admin(org: str, subject: str) -> bool:
    """Whether a live org admin row of `org` names `subject`. A sign-in reads the row under
    the login handle as stored, which `subject` may spell in another case: compared in any
    case, as grants are."""
    lowered = subject.lower()
    return any(admin.lower() == lowered for admin in await org_admins.admins(org))


def _platform_admin(reader: ReaderIdentity, *, every_source: bool) -> bool:
    """Whether a sign-in of the person carries platform_admin (`login.platform_roles`): the
    deployment's list names one of their verified emails, or their login handle. The list
    is the deployment's, so a caller who is no platform admin is told of a handle entry
    only for a person with a verified email in the org: an address with no account there
    is answered as one with no admin role."""
    handle = reader.subject if every_source or reader.emails else ""
    return any(
        platform_roles(handle, verified_email=email) == ["platform_admin"]
        for email in reader.emails or ("",)
    )


async def _judged(
    org: str, held: list[_Copy], docs: dict[Pair, dict[str, Any]], reader: ReaderIdentity
) -> list[tuple[bool, list[AccessCode]]]:
    """Each held copy's list judged for `reader`: whether it admits them, and why, with
    whether search and listing show it to them, as a read decides from its source's row
    (`source_access.opts_in`, `classifies`)."""
    at = source_access.now()
    lists = {c.pair: from_json(docs[c.pair].get("access_json") or "") for c in held}
    listings = {
        (r["namespace"], r["source_id"]): r
        for r in await store.listings(org, [c.key for c in held if not c.assigned])
    }
    groups = await _groups(org, held, lists, reader.emails, at) if reader.emails else {}
    owners: dict[str, str] = {}
    judged: list[tuple[bool, list[AccessCode]]] = []
    for copy in held:
        if copy.closed_to(reader.subject):
            judged.append((False, ["not_listed"]))
            continue
        access = lists[copy.pair]
        current, stale = groups.get(copy.key, (frozenset(), frozenset()))
        judged.append(
            list_reasons(
                access,
                fresh=await _fresh(org, copy, access, listings.get(copy.key), at),
                subject=reader.subject,
                canonical_owner=await _owner(org, access, owners) if reader.subject else "",
                emails=reader.emails,
                domains=reader.domains,
                groups=current,
                stale_groups=stale,
                opted_in=source_access.opts_in(copy.source),
                classified=source_access.classifies(copy.source),
            )
        )
    return judged


async def _fresh(
    org: str, copy: _Copy, access: AccessList, listing: dict[str, Any] | None, at: datetime
) -> bool:
    """Whether the copy's evidence is within its source's bound, as a read judges it: an
    assigned source's copy by its own list's read time against the registration's bound,
    any other by its source's listing, a crawl's of its current generation. A registration
    rewritten since, or one that no longer decodes, holds no current evidence."""
    row = copy.source
    if copy.assigned:
        source = await _registration(org, row)
        if source is None:
            return False
        try:
            config, _items = decode_assigned_source(source)
        except AssignedSourceRefused:
            return False
        return access_list.fresh(access, bound_s=assigned_bound_s(config), now=at)
    if listing is None:
        return False
    if row["credential_mode"] == "crawl":
        source = await _registration(org, row)
        if source is None or listing.get("crawl_generation") != source.crawl_generation:
            return False
    return fresh(listing["started_at"], at, settings.knowledge_source_acl_stale_seconds)


async def _registration(org: str, row: dict[str, Any]) -> KnowledgeSource | None:
    """The source's latest registration while it is still the mirrored one `row` names."""
    source = await source_store.latest_source(org, row["namespace"], row["name"])
    if source is None or source.source_id != row["source_id"] or source.access != MIRRORED_ACCESS:
        return None
    return source


async def _groups(
    org: str,
    held: list[_Copy],
    lists: dict[Pair, AccessList],
    emails: frozenset[str],
    at: datetime,
) -> dict[Pair, tuple[frozenset[str], frozenset[str]]]:
    """Of each copy's listed groups, by (mirror, source id), those whose membership holds
    one of `emails`: read within the bound, and read past it. A source assigned to a worker
    subject reads no membership, so its groups admit nobody."""
    wanted = sorted(
        {(*c.key, group) for c in held if not c.assigned for group in lists[c.pair].groups}
    )
    if not wanted:
        return {}
    requested = set(wanted)
    found: dict[Pair, tuple[set[str], set[str]]] = {}
    for row in await store.group_members(org, wanted):
        if source_access.member_evidence(row, requested, emails, at, keep_stale=True):
            current, stale = found.setdefault((row["namespace"], row["source_id"]), (set(), set()))
            within = fresh(row["read_at"], at, settings.knowledge_source_acl_stale_seconds)
            (current if within else stale).add(row["group"])
    return {key: (frozenset(c), frozenset(s)) for key, (c, s) in found.items()}


async def _owner(org: str, access: AccessList, owners: dict[str, str]) -> str:
    """The canonical subject of the list's owner, read once per owner into `owners`."""
    if not access.owner:
        return ""
    if access.owner not in owners:
        owners[access.owner] = await canonical_subject(org, access.owner)
    return owners[access.owner]
