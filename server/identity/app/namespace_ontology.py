"""namespace.register_ontology + namespace.list_ontology.

Operator/admin surface for typed entity/relation registration.
Reads + writes loom.namespace_ontology. The accepted entries are read once
per namespace and cached (`load_ontology`): the extraction prompt offers the
entity types and verbs, the triple writer reads the verbs' cardinality, and
`facts.list` and `facts.related` read the accepted types.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import NamedTuple

from server.core.ch import get_client
from server.core.ttl_cache import TtlCache
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceListOntologyOutput,
    NamespaceRegisterOntologyInput,
    NamespaceRegisterOntologyOutput,
    _OntologyEntry,
)
from server.settings import settings


async def handle_namespace_register_ontology(
    input: NamespaceRegisterOntologyInput,
) -> NamespaceRegisterOntologyOutput:
    from server.auth.context import current_auth

    actor = ""
    auth = current_auth()
    if auth is not None and auth.subject:
        actor = auth.subject

    ch = get_client()
    now = datetime.now(UTC).replace(tzinfo=None)
    await ch.insert(
        "loom.namespace_ontology",
        [
            {
                "org": input.org,
                "namespace": input.namespace,
                "kind": input.kind,
                "name": input.name,
                "status": input.status,
                "description": input.description,
                "cardinality": (
                    input.cardinality if input.kind in ("relation_verb", "attribute") else ""
                ),
                "created_by": actor,
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    _ontology_cache.pop((input.org, input.namespace), None)
    return NamespaceRegisterOntologyOutput(
        registered=True,
        org=input.org,
        namespace=input.namespace,
        kind=input.kind,
        name=input.name,
        status=input.status,
    )


async def handle_namespace_list_ontology(
    input: NamespaceListOntologyInput,
) -> NamespaceListOntologyOutput:
    """List the ontology terms (entity and relation kinds) registered for a namespace."""
    ch = get_client()
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, object] = {"org": input.org, "ns": input.namespace}
    if input.kind is not None:
        where.append("kind = {kind:String}")
        params["kind"] = input.kind
    if input.status is not None:
        where.append("status = {status:String}")
        params["status"] = input.status

    rows = await ch.query_all(
        f"""
        SELECT kind, name, status, description, cardinality, created_by, updated_at
        FROM loom.namespace_ontology FINAL
        WHERE {" AND ".join(where)}
        ORDER BY kind ASC, name ASC
        """,
        params=params,
    )
    entries = [
        _OntologyEntry(
            kind=str(r["kind"]),
            name=str(r["name"]),
            status=str(r["status"]),
            description=str(r.get("description") or ""),
            cardinality=str(r.get("cardinality") or ""),
            created_by=str(r.get("created_by") or ""),
            updated_at=r["updated_at"],
        )
        for r in rows
    ]
    return NamespaceListOntologyOutput(
        entries=entries,
        org=input.org,
        namespace=input.namespace,
    )


# The characters of an entity type's description extraction is shown, and the most a
# drafted definition keeps. Not a setting: it bounds the prompt.
DESCRIPTION_CHARS = 160


class OntologyEntry(NamedTuple):
    kind: str
    name: str
    description: str
    cardinality: str


# (org, namespace) -> (loaded_at_monotonic, accepted entries by kind, then name), kept the TTL
# read at the put; the setting is live, so a reader checks the age too.
_ontology_cache: TtlCache[tuple[str, str], tuple[float, tuple[OntologyEntry, ...]]] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    # `LOOM_PROCESS_CACHE_ENTRIES` sizes caches by name; renaming this one would drop an
    # operator's configured size.
    name="identity.ontology_cardinality",
    maxsize=50_000,
)


async def load_ontology(org: str, namespace: str) -> tuple[OntologyEntry, ...]:
    """The namespace's accepted ontology entries, by kind and name.

    Every extraction, triple write and typed facts read loads it, so it is cached per process
    (`namespace_ontology_cardinality_ttl_s`); register_ontology drops the entry so a
    fresh registration reaches the next write. Empty on cold namespaces. A failed read
    raises and is not cached, so the next call reads again."""
    key = (org, namespace)
    now = time.monotonic()
    hit = _ontology_cache.get(key)
    if hit is not None and now - hit[0] < settings.namespace_ontology_cardinality_ttl_s:
        return hit[1]
    # The extraction prompt shows a type's description as cut here; a verb's is unused.
    rows = await get_client().query_all(
        """
        SELECT kind, name, cardinality,
               if(kind = 'entity_type', leftUTF8(description, {chars:UInt32}), '')
                   AS description
        FROM loom.namespace_ontology FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND status = 'accepted'
        ORDER BY kind, name
        """,
        params={"org": org, "ns": namespace, "chars": DESCRIPTION_CHARS},
    )
    entries = tuple(
        OntologyEntry(
            str(r.get("kind") or ""),
            str(r.get("name") or ""),
            str(r.get("description") or ""),
            str(r.get("cardinality") or ""),
        )
        for r in rows
    )
    _ontology_cache.put(key, (now, entries), started=now)
    return entries


async def load_namespace_ontology(org: str, namespace: str) -> dict[str, list[str]]:
    """{kind: [accepted names]} for the namespace; empty lists on a cold one. A failed read
    raises, for the warnings check that reports it."""
    out: dict[str, list[str]] = {"entity_type": [], "relation_verb": []}
    for entry in await load_ontology(org, namespace):
        out.setdefault(entry.kind, []).append(entry.name)
    return out


async def load_relation_cardinality(org: str, namespace: str) -> dict[str, str]:
    """{lemma relation: "one" | "many"} declared for the namespace, read by the triple
    writer before its seed list on every write; empty when the read fails, so the writer
    falls through to its seed list, never to a guess."""
    from server.memory.domain.graph_quality import declared_cardinality

    try:
        entries = await load_ontology(org, namespace)
    except Exception:  # noqa: BLE001 — a cardinality read never blocks a write
        return {}
    return declared_cardinality(
        (e.name, e.cardinality) for e in entries if e.kind == "relation_verb" and e.cardinality
    )
