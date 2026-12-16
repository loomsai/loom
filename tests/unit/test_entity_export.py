"""Export a namespace's entity graph to GraphML / JSON-LD, with
per-edge provenance and an honesty note (a path is declared, not proven)."""

from __future__ import annotations

import json
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from server.memory.app import entity_export
from server.memory.app.entity_export import (
    CoEdge,
    EntityGraph,
    Triple,
    clustered,
    export_entity_graph,
    fetch_graph,
    to_graphml,
    to_jsonld,
)
from server.memory.app.identity import EntityIdentity
from tests.unit import clickhouse_local as local
from tests.unit.ch_fake import namespace_identity


def _graph() -> EntityGraph:
    return EntityGraph(
        org="o",
        namespace="n",
        co_edges=[CoEdge(a="Ada", b="Lovelace", co_occur=5, last_seen="2026-02-01 00:00:00")],
        triples=[
            Triple(
                "Ada",
                "wrote",
                "the first program",
                co_occur=2,
                confidence=0.9,
                provenance="extracted",
                last_seen="2026-02-02 00:00:00",
            ),
            Triple(
                "Ada", "is likely", "an analyst", co_occur=1, confidence=0.4, provenance="inferred"
            ),
        ],
    )


def test_nodes_are_deduped_and_first_seen_ordered() -> None:
    g = _graph()
    # Ada (edge.a), Lovelace (edge.b), then the two triple objects; Ada not repeated
    assert g.nodes() == ["Ada", "Lovelace", "the first program", "an analyst"]


def test_graphml_is_valid_xml_with_provenance_and_honesty_note() -> None:
    xml = to_graphml(_graph())
    assert xml.startswith("<?xml")
    assert "declared" in xml and "not proof" in xml  # honesty note present
    root = ET.fromstring(xml.split("?>", 1)[1])  # parses = well-formed
    ns = "{http://graphml.graphdrawing.org/xmlns}"
    labels = {n.find(f"{ns}data").text for n in root.iter(f"{ns}node")}
    assert {"Ada", "Lovelace", "an analyst"} <= labels
    edges = list(root.iter(f"{ns}edge"))
    # one co-occurrence (undirected) + two triples (directed by default)
    assert sum(e.get("directed") == "false" for e in edges) == 1
    datas = [d.text for e in edges for d in e.findall(f"{ns}data")]
    assert "extracted" in datas and "inferred" in datas and "co_occurrence" in datas


def test_graphml_escapes_xml_special_chars() -> None:
    g = EntityGraph(org="o", namespace="n", co_edges=[CoEdge(a="A & B <x>", b='"C"', co_occur=1)])
    xml = to_graphml(g)
    root = ET.fromstring(xml.split("?>", 1)[1])  # would raise if escaping were wrong
    ns = "{http://graphml.graphdrawing.org/xmlns}"
    labels = {n.find(f"{ns}data").text for n in root.iter(f"{ns}node")}
    assert "A & B <x>" in labels and '"C"' in labels


def test_jsonld_has_context_graph_note_and_provenance() -> None:
    doc = json.loads(to_jsonld(_graph()))
    assert doc["@context"]["loom"].startswith("https://")
    assert "declared" in doc["loom:note"]
    types = [it["@type"] for it in doc["@graph"]]
    assert types.count("loom:Entity") == 4
    assert "loom:CoOccurrence" in types and "loom:Statement" in types
    stmts = [it for it in doc["@graph"] if it["@type"] == "loom:Statement"]
    assert {s["provenance"] for s in stmts} == {"extracted", "inferred"}
    # subject/object reference entity @ids, not raw strings
    ids = {it["@id"] for it in doc["@graph"] if it["@type"] == "loom:Entity"}
    assert all(s["subject"] in ids and s["object"] in ids for s in stmts)


class _FakeCH:
    """query_all dispatches on which table the SQL names."""

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params == {"org": "o", "ns": "n"}
        if "entity_edges" in sql:
            return [
                {
                    "entity_a": "Ada",
                    "entity_b": "Grace",
                    "co_occur": 3,
                    "last_seen": "2026-02-01 00:00:00",
                    "valid_from": None,
                    "valid_to": None,
                }
            ]
        return [
            {
                "subject": "Ada",
                "relation": "knows",
                "object": "Grace",
                "co_occur": 1,
                "confidence": 1.0,
                "provenance": "extracted",
                "last_seen": "",
            }
        ]


async def test_export_dispatches_and_rejects_unknown_format() -> None:
    ch = _FakeCH()
    xml = await export_entity_graph(ch, org="o", namespace="n", fmt="graphml", stored_names=True)
    assert "Grace" in xml and xml.startswith("<?xml")
    js = json.loads(
        await export_entity_graph(ch, org="o", namespace="n", fmt="jsonld", stored_names=True)
    )
    assert any(it.get("label") == "Grace" for it in js["@graph"])
    with pytest.raises(ValueError, match="unknown format"):
        await export_entity_graph(ch, org="o", namespace="n", fmt="dot", stored_names=True)


def _stored() -> EntityGraph:
    return EntityGraph(
        org="o",
        namespace="n",
        co_edges=[
            CoEdge(a="ada", b="grace", co_occur=3),
            CoEdge(a="ada lovelace", b="grace", co_occur=2),
            CoEdge(a="ada", b="ada lovelace", co_occur=1),
            CoEdge(a="todo", b="grace", co_occur=4),
        ],
        triples=[
            Triple("ada lovelace", "knows", "grace", provenance="extracted"),
            Triple("grace", "fixes", "todo", provenance="extracted"),
        ],
    )


def test_a_cluster_is_one_node_with_its_aliases_and_a_hidden_name_none() -> None:
    """`ada lovelace` is joined to `ada` and `todo` is no entity: one `ada` node, aliased
    `ada lovelace`, every fact between it and `grace` kept as stored, the co-occurrence
    inside the cluster and every fact of `todo` left out. Fails when the export names a
    node by a member, keeps a hidden name, or drops the decisions."""
    names = namespace_identity({"ada lovelace": "ada"}, hidden=["todo"])
    graph = clustered(_stored(), names)
    assert graph.nodes() == ["ada", "grace"]
    assert [(e.a, e.b, e.co_occur) for e in graph.co_edges] == [
        ("ada", "grace", 3),
        ("ada", "grace", 2),
    ]
    assert [(t.subject, t.relation, t.object) for t in graph.triples] == [("ada", "knows", "grace")]
    assert graph.aliases == {"ada": ["ada lovelace"]}
    assert graph.decisions == list(names.facts.decisions.ordered)

    ns = "{http://graphml.graphdrawing.org/xmlns}"
    root = ET.fromstring(to_graphml(graph).split("?>", 1)[1])
    data = {d.get("key"): d.text for n in root.iter(f"{ns}node") for d in n.iter(f"{ns}data")}
    assert json.loads(data["d_aliases"]) == ["ada lovelace"]
    [made] = json.loads(root.find(f"{ns}graph/{ns}data").text)
    assert (made["decision"], made["entity"], made["actor"]) == ("not_entity", "todo", "human:ana")

    doc = json.loads(to_jsonld(graph))
    [ada] = [it for it in doc["@graph"] if it.get("label") == "ada"]
    assert [a["label"] for a in ada["owl:sameAs"]] == ["ada lovelace"]
    assert doc["@context"]["owl"].startswith("http://www.w3.org/2002/07/owl")
    assert [d["decision_id"] for d in doc["loom:decisions"]] == ["hide-todo"]


def test_graphml_writes_a_name_as_stored_in_its_aliases_and_its_decisions() -> None:
    # Fails when one of the two JSON lists escapes a name the other writes as it is.
    graph = clustered(
        EntityGraph(
            org="o",
            namespace="n",
            co_edges=[
                CoEdge(a="zoë", b="grace", co_occur=1),
                CoEdge(a="tâche", b="grace", co_occur=1),
            ],
        ),
        namespace_identity({"zoë": "zoé"}, hidden=["tâche"]),
    )
    ns = "{http://graphml.graphdrawing.org/xmlns}"
    root = ET.fromstring(to_graphml(graph).split("?>", 1)[1])
    decided = root.find(f"{ns}graph/{ns}data").text
    assert '"entity": "tâche"' in decided
    [aliases] = [d.text for d in root.iter(f"{ns}data") if d.get("key") == "d_aliases"]
    assert aliases == '["zoë"]'


async def test_the_export_reads_the_namespace_identity_unless_asked_for_stored_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def mapping(org: str, namespace: str, *, ch: Any = None) -> EntityIdentity:
        return namespace_identity({"Grace": "Ada"})

    monkeypatch.setattr(entity_export.identity, "namespace_mapping", mapping)
    ch = _FakeCH()
    clustered_doc = json.loads(await export_entity_graph(ch, org="o", namespace="n", fmt="jsonld"))
    assert {it["label"] for it in clustered_doc["@graph"] if "label" in it} == {"Ada"}
    [node] = [it for it in clustered_doc["@graph"] if it.get("@type") == "loom:Entity"]
    assert node["label"] == "Ada" and node["owl:sameAs"][0]["label"] == "Grace"
    stored = json.loads(
        await export_entity_graph(ch, org="o", namespace="n", fmt="jsonld", stored_names=True)
    )
    assert {it["label"] for it in stored["@graph"] if "label" in it} == {"Ada", "Grace"}


@pytest.mark.skipif(local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_live_graph_is_read_from_the_columns_its_statements_alias() -> None:
    """Fails when a statement of the export reads its own aggregate alias where it means
    the column: `valid_to` in the WHERE of the edges, or `last_seen` inside `argMax` of
    the triples. ClickHouse refuses both, so the export of a live graph fails."""
    ch = local.LocalCH(
        local.ddl("entity_edges"),
        local.ddl("entity_triples"),
        "INSERT INTO loom.entity_edges (org, namespace, entity_a, entity_b, co_occur, valid_to) "
        "VALUES ('o', 'n', 'Ada', 'Grace', 2, NULL), "
        "('o', 'n', 'Ada', 'Grace', 3, now() + INTERVAL 1 DAY), "
        "('o', 'n', 'Ada', 'Grace', 7, '2000-01-01 00:00:00')",
        "INSERT INTO loom.entity_triples (org, namespace, subject, relation, object, co_occur, "
        "confidence, provenance, last_seen, valid_to) VALUES "
        "('o', 'n', 'Grace', 'wrote', 'the compiler', 1, 0.5, 'inferred', "
        "'2030-01-01 00:00:00', NULL), "
        "('o', 'n', 'Grace', 'wrote', 'the compiler', 2, 0.9, 'extracted', "
        "'2030-01-02 00:00:00', NULL), "
        "('o', 'n', 'Grace', 'wrote', 'the compiler', 7, 1.0, 'ended', "
        "'2030-01-03 00:00:00', '2000-01-01 00:00:00')",
    )
    graph = await fetch_graph(ch, org="o", namespace="n")
    # The row whose period ended is in neither sum.
    assert [(e.a, e.b, e.co_occur) for e in graph.co_edges] == [("Ada", "Grace", 5)]
    assert graph.triples == [
        Triple(
            subject="Grace",
            relation="wrote",
            object="the compiler",
            co_occur=3,
            confidence=pytest.approx(0.9),
            provenance="extracted",
            last_seen="2030-01-02 00:00:00",
        )
    ]
