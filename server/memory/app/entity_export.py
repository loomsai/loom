"""Export a namespace's entity graph to a standard interchange format.

loom stores every co-occurrence edge (`loom.entity_edges`) and every
subject–relation–object triple (`loom.entity_triples`). This module hands that
graph to an external tool — Gephi, rdflib, Protégé — for inspection or layout:
it reads the live graph for one namespace and serialises it
to GraphML (XML, for graph tools) or JSON-LD (for RDF/linked-data tools).

Honesty ("evidence does not promote itself"):
every edge carries its `provenance` and every co-occurrence its `co_occur`
weight, and both formats carry a top-level note stating that a path in this
graph is a DECLARED co-occurrence or an extracted/inferred relationship — not
proof of a verified fact or of a runtime blast radius. The export shows what
loom recorded and how it came to record it; it does not launder that into
certainty.

Identity: each node is a cluster of the namespace's identity under its display name,
with its other stored names as aliases (an `aliases` attribute in GraphML, `owl:sameAs`
in JSON-LD), a fact that names a hidden name is left out, and the person decisions in
force travel with the graph. `stored_names` exports the names as stored instead.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

from server.memory.app import graph_support, identity
from server.memory.domain.entity_identity import Decision
from server.memory.store import graph_reads

_NOTE = (
    "A path in this graph is a declared co-occurrence or an "
    "extracted/inferred relationship loom recorded, not proof of a verified "
    "fact or of a runtime blast radius. Read edge provenance and weight before "
    "relying on any edge."
)
_STORED_NOTE = (
    " This export holds every stored fact that was not retired, including facts "
    "that only deleted or revised memories stated."
)
_NS = "https://loom.clickhouse.com/ns#"
_OWL = "http://www.w3.org/2002/07/owl#"


@dataclass
class CoEdge:
    a: str
    b: str
    co_occur: int
    last_seen: str = ""
    valid_from: str = ""
    valid_to: str = ""


@dataclass
class Triple:
    subject: str
    relation: str
    object: str
    co_occur: int = 1
    confidence: float = 1.0
    provenance: str = ""
    last_seen: str = ""


@dataclass
class EntityGraph:
    org: str
    namespace: str
    co_edges: list[CoEdge] = field(default_factory=list)
    triples: list[Triple] = field(default_factory=list)
    # The export holds every stored row, not only what a live memory states.
    stored: bool = False
    # Each node's other stored names: the names of its cluster in the namespace's identity.
    aliases: dict[str, list[str]] = field(default_factory=dict)
    # The person decisions in force that shaped the clusters.
    decisions: list[Decision] = field(default_factory=list)

    def nodes(self) -> list[str]:
        """Every distinct entity, in first-seen order (stable output)."""
        seen: dict[str, None] = {}
        for e in self.co_edges:
            seen.setdefault(e.a, None)
            seen.setdefault(e.b, None)
        for t in self.triples:
            seen.setdefault(t.subject, None)
            seen.setdefault(t.object, None)
        return list(seen)


def _s(v: Any) -> str:
    return "" if v is None else str(v)


def _note(graph: EntityGraph) -> str:
    """The note both formats carry: what a path is, and whether the export is of the
    stored rows."""
    return _NOTE + (_STORED_NOTE if graph.stored else "")


async def fetch_graph(ch: Any, *, org: str, namespace: str, live_only: bool = True) -> EntityGraph:
    """Read the entity graph of one namespace. `live_only` keeps the facts whose
    interval has not ended and, once the relink pass has gone past the namespace, only
    those a live row's current value names (`store.graph_reads`). Without it every
    stored row that was not retired is read, and the export says so."""
    params = {"org": org, "ns": namespace}
    supported = live_only and await graph_support.applies(org, namespace)
    edge_rows = await ch.query_all(
        graph_reads.export_pairs_sql(live_only=live_only, supported=supported), params
    )
    triple_rows = await ch.query_all(
        graph_reads.export_relations_sql(live_only=live_only, supported=supported), params
    )
    return EntityGraph(
        org=org,
        namespace=namespace,
        stored=not live_only,
        co_edges=[
            CoEdge(
                a=_s(r.get("entity_a")),
                b=_s(r.get("entity_b")),
                co_occur=int(r.get("co_occur") or 0),
                last_seen=_s(r.get("last_seen")),
                valid_from=_s(r.get("valid_from")),
                valid_to=_s(r.get("valid_to")),
            )
            for r in edge_rows
        ],
        triples=[
            Triple(
                subject=_s(r.get("subject")),
                relation=_s(r.get("relation")),
                object=_s(r.get("object")),
                co_occur=int(r.get("co_occur") or 0),
                confidence=float(r.get("confidence") or 0.0),
                provenance=_s(r.get("provenance")),
                last_seen=_s(r.get("last_seen")),
            )
            for r in triple_rows
        ],
    )


def clustered(graph: EntityGraph, names: identity.EntityIdentity) -> EntityGraph:
    """`graph` with one node per cluster of the namespace's identity `names`: each stored
    name read as its cluster's display name, with the cluster's other visible names as
    its aliases. A fact that names a hidden name is left out, and so is a co-occurrence
    inside one cluster; the facts between two clusters stay one edge each, with their own
    provenance."""

    def shown(*ends: str) -> bool:
        return not any(names.hidden(e) for e in ends)

    out = EntityGraph(
        org=graph.org,
        namespace=graph.namespace,
        stored=graph.stored,
        co_edges=[
            replace(e, a=names.display(e.a), b=names.display(e.b))
            for e in graph.co_edges
            if shown(e.a, e.b) and names.display(e.a) != names.display(e.b)
        ],
        triples=[
            replace(t, subject=names.display(t.subject), object=names.display(t.object))
            for t in graph.triples
            if shown(t.subject, t.object)
        ],
        decisions=list(names.facts.decisions.ordered),
    )
    for node in out.nodes():
        cluster = names.by_name.get(node)
        others = (
            [n for n in cluster.readable(cap=len(cluster.names)) if n != node] if cluster else []
        )
        if others:
            out.aliases[node] = others
    return out


def _decision(d: Decision) -> dict[str, str]:
    return {
        "decision_id": d.decision_id,
        "decision": d.kind,
        "entity": d.entity,
        "other": d.other,
        "keep": d.keep,
        "actor": d.actor,
        "decided_at": d.decided_at.isoformat(),
    }


def to_graphml(graph: EntityGraph) -> str:
    """GraphML with synthetic node ids (entity text in the `label` data), one
    directed graph: co-occurrence edges are marked `directed="false"`, triples
    directed. Edge data carries kind/relation/weight/provenance/confidence."""
    root = ET.Element("graphml", {"xmlns": "http://graphml.graphdrawing.org/xmlns"})
    root.append(ET.Comment(f" {_note(graph)} "))
    keys = [
        ("d_decisions", "graph", "decisions", "string"),
        ("d_label", "node", "label", "string"),
        ("d_aliases", "node", "aliases", "string"),
        ("d_kind", "edge", "kind", "string"),
        ("d_relation", "edge", "relation", "string"),
        ("d_weight", "edge", "co_occur", "long"),
        ("d_prov", "edge", "provenance", "string"),
        ("d_conf", "edge", "confidence", "double"),
        ("d_seen", "edge", "last_seen", "string"),
    ]
    for kid, dom, name, typ in keys:
        ET.SubElement(
            root,
            "key",
            {"id": kid, "for": dom, "attr.name": name, "attr.type": typ},
        )
    g = ET.SubElement(root, "graph", {"id": f"{graph.namespace}", "edgedefault": "directed"})
    if graph.decisions:
        decided = [_decision(d) for d in graph.decisions]
        _data(g, "d_decisions", json.dumps(decided, ensure_ascii=False))
    ids = {name: f"n{i}" for i, name in enumerate(graph.nodes())}
    for name, nid in ids.items():
        node = ET.SubElement(g, "node", {"id": nid})
        _data(node, "d_label", name)
        if name in graph.aliases:
            # A JSON list: a stored name can hold any separator.
            _data(node, "d_aliases", json.dumps(graph.aliases[name], ensure_ascii=False))
    ei = 0
    for e in graph.co_edges:
        edge = ET.SubElement(
            g, "edge", {"id": f"e{ei}", "source": ids[e.a], "target": ids[e.b], "directed": "false"}
        )
        _data(edge, "d_kind", "co_occurrence")
        _data(edge, "d_weight", str(e.co_occur))
        _data(edge, "d_prov", "observed")
        _data(edge, "d_seen", e.last_seen)
        ei += 1
    for t in graph.triples:
        edge = ET.SubElement(
            g, "edge", {"id": f"e{ei}", "source": ids[t.subject], "target": ids[t.object]}
        )
        _data(edge, "d_kind", "triple")
        _data(edge, "d_relation", t.relation)
        _data(edge, "d_weight", str(t.co_occur))
        _data(edge, "d_prov", t.provenance or "unknown")
        _data(edge, "d_conf", f"{t.confidence:.4g}")
        _data(edge, "d_seen", t.last_seen)
        ei += 1
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def _data(parent: ET.Element, key: str, value: str) -> None:
    el = ET.SubElement(parent, "data", {"key": key})
    el.text = value


def to_jsonld(graph: EntityGraph) -> str:
    """JSON-LD: an `@graph` of Entity nodes, CoOccurrence edges and Statement
    (triple) edges, with a top-level honesty note and per-edge provenance."""
    ids = {name: f"{_NS}entity/{i}" for i, name in enumerate(graph.nodes())}
    items: list[dict[str, Any]] = []
    for name, nid in ids.items():
        item: dict[str, Any] = {"@id": nid, "@type": "loom:Entity", "label": name}
        if name in graph.aliases:
            item["owl:sameAs"] = [
                {"@id": f"{_NS}name/{quote(alias, safe='')}", "label": alias}
                for alias in graph.aliases[name]
            ]
        items.append(item)
    for e in graph.co_edges:
        items.append(
            {
                "@type": "loom:CoOccurrence",
                "source": ids[e.a],
                "target": ids[e.b],
                "co_occur": e.co_occur,
                "provenance": "observed",
                "last_seen": e.last_seen,
            }
        )
    for t in graph.triples:
        items.append(
            {
                "@type": "loom:Statement",
                "subject": ids[t.subject],
                "loom:relation": t.relation,
                "object": ids[t.object],
                "co_occur": t.co_occur,
                "confidence": round(t.confidence, 4),
                "provenance": t.provenance or "unknown",
                "last_seen": t.last_seen,
            }
        )
    doc = {
        "@context": {
            "loom": _NS,
            "owl": _OWL,
            "label": "loom:label",
            "source": {"@id": "loom:source", "@type": "@id"},
            "target": {"@id": "loom:target", "@type": "@id"},
            "subject": {"@id": "loom:subject", "@type": "@id"},
            "object": {"@id": "loom:object", "@type": "@id"},
        },
        "loom:namespace": graph.namespace,
        "loom:note": _note(graph),
        "@graph": items,
    }
    if graph.decisions:
        doc["loom:decisions"] = [_decision(d) for d in graph.decisions]
    return json.dumps(doc, indent=2, ensure_ascii=False)


async def export_entity_graph(
    ch: Any,
    *,
    org: str,
    namespace: str,
    fmt: str,
    live_only: bool = True,
    stored_names: bool = False,
) -> str:
    """Fetch and serialise. `fmt` in {"graphml", "jsonld"}. Each node is a cluster of
    the namespace's identity (`clustered`), unless `stored_names`."""
    if stored_names:
        graph = await fetch_graph(ch, org=org, namespace=namespace, live_only=live_only)
    else:
        stored, names = await asyncio.gather(
            fetch_graph(ch, org=org, namespace=namespace, live_only=live_only),
            identity.namespace_mapping(org, namespace, ch=ch),
        )
        graph = clustered(stored, names)
    if fmt == "graphml":
        return to_graphml(graph)
    if fmt == "jsonld":
        return to_jsonld(graph)
    raise ValueError(f"unknown format {fmt!r} (expected graphml or jsonld)")
