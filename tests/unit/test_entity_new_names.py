"""The resolver maps each name the alias map has never seen, once, from the stored names
sharing a blocking key with it, and never rewrites a map row."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_var
from server.core.ch_writes import async_insert_settings, committed_insert_settings
from server.memory.app.entity_resolution import resolve_entities_for_write
from server.memory.store import entity_identity as store

ORG, NS = "o", "n"
NOW = datetime(2026, 2, 3, 4, 5, 6)
DECIDED = datetime(2026, 1, 2, 3, 4, 5)


def _like(pattern: str) -> re.Pattern[str]:
    """A `LIKE` pattern as a regular expression: `_` one character, `%` any run, and a
    character after `\\` itself."""
    wildcards = {"_": ".", "%": ".*"}
    return re.compile(
        "".join(wildcards.get(t) or re.escape(t[-1]) for t in re.findall(r"\\.|.", pattern, re.S)),
        re.S,
    )


class TablesCH:
    """The map, key, decision and degree tables of one namespace, held in memory and
    answering the statements the resolver makes."""

    def __init__(self) -> None:
        self.map: dict[str, str] = {}
        self.keys: set[tuple[str, str, int, str]] = set()
        self.decisions: list[dict[str, Any]] = []
        self.degree: dict[str, int] = {}
        self.identity_key_recent = False
        self.fail_on = ""
        self.reads: list[tuple[str, bool]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    def store(self, mention: str, canonical: str = "") -> None:
        """A name stored by an earlier write: its map row and its keys."""
        self.map[mention] = canonical or mention
        self.keys |= {
            (r["kind"], r["key"], r["clen"], r["name"]) for r in store.key_rows(ORG, NS, [mention])
        }

    def decide(self, kind: str, entity: str, other: str = "") -> None:
        n = len(self.decisions)
        for name in filter(None, (entity, other)):
            self.decisions.append(
                {
                    "decision_id": f"d{n}",
                    "kind": kind,
                    "entity": entity,
                    "other": other,
                    "keep": "",
                    "actor": "a",
                    "decided_at": DECIDED,
                    "revoked_at": None,
                    "version": 1,
                    "name": name,
                }
            )

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        p = params or {}
        self.reads.append((sql, sequential_reads_var.get()))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("read failed")
        if "namespace_write_keys" in sql:
            return [{"key": k} for k in p["keys"]] if self.identity_key_recent else []
        if "member_rows" in sql:
            rows = []
            for head in p["heads"]:
                members = sorted(m for m, c in self.map.items() if c == head and m != head)
                rows += [
                    {"canonical_text": head, "mention_text": m, "inner_rows": 0} for m in members
                ]
            return rows
        if "loom.entity_canonical_map" in sql:
            return [
                {
                    "mention_text": n,
                    "canonical_text": self.map[n],
                    "strategy": "",
                    "confidence": 1.0,
                    "created_at": DECIDED,
                }
                for n in p["names"]
                if n in self.map
            ]
        if "loom.entity_decisions" in sql:
            return [
                {k: v for k, v in d.items() if k != "name"}
                for d in self.decisions
                if d["name"] in p["names"] and d["kind"] in p["kinds"]
            ]
        if "loom.entity_degree" in sql:
            return [{"entity": n, "n": self.degree[n]} for n in p["names"] if n in self.degree]
        if "LIKE" in sql:
            longer, deeper = _like(p["longer"]), _like(p["deeper"])
            return [
                {"key": key, "clen": clen, "name": name}
                for kind, key, clen, name in sorted(self.keys)
                if kind == "i" and longer.fullmatch(key) and not deeper.fullmatch(key)
            ][: p["cap"]]
        if "loom.entity_name_keys" in sql:
            windowed, plain = set(p["windowed"]), set(p["plain"])
            return [
                {"kind": kind, "key": key, "clen": clen, "name": name}
                for kind, key, clen, name in sorted(self.keys)
                if (kind, key, clen) in windowed or (kind, key) in plain
            ]
        raise AssertionError(sql)

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows, settings or {}))
        for r in rows:
            if table == store.MAP:
                self.map[r["mention_text"]] = r["canonical_text"]
            else:
                self.keys.add((r["kind"], r["key"], r["clen"], r["name"]))

    def written(self) -> dict[str, tuple[str, str]]:
        """The map rows this resolution inserted: mention -> (canonical, strategy)."""
        return {
            r["mention_text"]: (r["canonical_text"], r["strategy"])
            for table, rows, _ in self.inserts
            if table == store.MAP
            for r in rows
        }


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "naive_utc_now", lambda: NOW)


async def _resolve(ch: TablesCH, *mentions: str) -> dict[str, tuple[str, str]]:
    ch.inserts.clear()
    await resolve_entities_for_write(ORG, NS, list(mentions), ch=ch)
    return ch.written()


@pytest.mark.asyncio
async def test_a_new_name_joins_the_head_of_a_spelling_it_shares_a_key_with() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.store("northwind-ai", "northwindai")
    assert await _resolve(ch, "Northwind AI", "northwind-ai") == {
        "northwind ai": ("northwindai", "variant")
    }
    # Keys first, waited; then the map row, committed, every column.
    (keys, key_rows, key_settings), (table, rows, settings) = ch.inserts
    assert (keys, key_settings) == (store.KEYS, async_insert_settings())
    assert {r["name"] for r in key_rows} == {"northwind ai"}
    assert (table, settings) == (store.MAP, committed_insert_settings())
    assert rows == [
        {
            "org": ORG,
            "namespace": NS,
            "mention_text": "northwind ai",
            "canonical_text": "northwindai",
            "confidence": 1.0,
            "strategy": "variant",
            "evidence_count": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "tombstoned_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_a_name_with_a_map_row_is_never_mapped_again() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.store("northwind ai")
    assert await _resolve(ch, "Northwind AI", "northwindai") == {}
    assert ch.inserts == []
    # Two reads: the names' own rows and the decisions naming them.
    assert len(ch.reads) == 2


@pytest.mark.asyncio
async def test_one_edit_on_a_long_name_joins_by_score() -> None:
    ch = TablesCH()
    ch.store("naomi alderman")
    assert await _resolve(ch, "naomi alderdman") == {"naomi alderdman": ("naomi alderman", "fuzzy")}


@pytest.mark.asyncio
async def test_two_new_spellings_in_one_write_join_each_other() -> None:
    ch = TablesCH()
    assert await _resolve(ch, "Northwind AI", "northwind-ai") == {
        "northwind ai": ("northwind ai", "self"),
        "northwind-ai": ("northwind ai", "variant"),
    }
    # The identifier gate still keeps different digit runs apart.
    assert await _resolve(TablesCH(), "shard-1-2", "shard 12") == {
        "shard 12": ("shard 12", "self"),
        "shard-1-2": ("shard-1-2", "self"),
    }


@pytest.mark.asyncio
async def test_a_line_of_a_file_joins_the_file_under_a_diff_prefix() -> None:
    ch = TablesCH()
    ch.store("a/server/x.py")
    assert await _resolve(ch, "server/x.py:9") == {"server/x.py:9": ("a/server/x.py", "fuzzy")}


@pytest.mark.asyncio
async def test_a_cut_file_name_joins_the_file_it_continues_through_the_range() -> None:
    # No key of the cut name is filed for the file; only the prefix range finds it. The
    # deeper file is no candidate: the identifier gate refuses a `/` past the cut.
    ch = TablesCH()
    ch.store("server/memory/app/entity_resolution.py")
    ch.store("server/memory/app/entity_resolution/x.py")
    assert await _resolve(ch, "server/memory/app/entity_resolution") == {
        "server/memory/app/entity_resolution": (
            "server/memory/app/entity_resolution.py",
            "fuzzy",
        )
    }
    assert any("LIKE" in sql for sql, _ in ch.reads)


@pytest.mark.asyncio
async def test_the_identifier_gate_keeps_a_numbered_sibling_apart() -> None:
    ch = TablesCH()
    ch.store("payments-service-node-12")
    assert await _resolve(ch, "payments-service-node-13") == {
        "payments-service-node-13": ("payments-service-node-13", "self")
    }


@pytest.mark.asyncio
async def test_a_name_a_person_decision_names_maps_to_itself() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.decide("not_entity", "northwind ai")
    assert await _resolve(ch, "Northwind AI") == {"northwind ai": ("northwind ai", "self")}


@pytest.mark.asyncio
async def test_a_candidate_cut_from_its_head_is_skipped() -> None:
    # `northwind-ai` still points at `northwind labs`, which a person separated it from:
    # a new name joined to it would read as a member of that cluster.
    ch = TablesCH()
    ch.store("northwind labs")
    ch.store("northwind-ai", "northwind labs")
    ch.decide("different", "northwind-ai", "northwind labs")
    assert await _resolve(ch, "Northwind_AI") == {"northwind_ai": ("northwind_ai", "self")}


@pytest.mark.asyncio
async def test_a_hidden_head_is_no_target() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.decide("not_entity", "northwindai")
    assert await _resolve(ch, "Northwind AI") == {"northwind ai": ("northwind ai", "self")}


@pytest.mark.asyncio
async def test_spelling_variants_join_the_head_whose_star_has_the_most_degree() -> None:
    ch = TablesCH()
    ch.store("northwind-ai")
    ch.store("northwind_ai")
    ch.store("northwind.ai", "northwind-ai")
    ch.degree = {"northwind_ai": 5, "northwind-ai": 2, "northwind.ai": 4}
    assert await _resolve(ch, "Northwind AI") == {"northwind ai": ("northwind-ai", "variant")}


@pytest.mark.asyncio
async def test_the_namespace_size_changes_no_decision() -> None:
    small, large = TablesCH(), TablesCH()
    for ch in (small, large):
        ch.store("naomi alderman")
    for i in range(2000):
        large.store(f"unrelated name {i:04d}")
    assert await _resolve(small, "naomi alderdman") == await _resolve(large, "naomi alderdman")


@pytest.mark.asyncio
async def test_candidates_decisions_are_read_sequentially_after_a_decision() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.identity_key_recent = True
    await _resolve(ch, "Northwind AI")
    decision_reads = [seq for sql, seq in ch.reads if "loom.entity_decisions" in sql]
    # The new names' own read is plain; the candidates' rounds are sequential.
    assert decision_reads[0] is False
    assert decision_reads[1:] and all(decision_reads[1:])
    ch = TablesCH()
    ch.store("northwindai")
    await _resolve(ch, "Northwind AI")
    assert not any(seq for sql, seq in ch.reads)


@pytest.mark.asyncio
async def test_a_failed_read_writes_nothing_and_the_write_stands() -> None:
    ch = TablesCH()
    ch.store("northwindai")
    ch.fail_on = "loom.entity_name_keys"
    assert await _resolve(ch, "Northwind AI") == {}
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_candidates_head_two_hops_away_is_its_head() -> None:
    # `northwind-ai` -> `northwind ai inc` -> `northwindai`; the two names it points
    # through were stored before names were keyed, so only the candidate shares a key.
    ch = TablesCH()
    ch.map |= {"northwindai": "northwindai", "northwind ai inc": "northwindai"}
    ch.store("northwind-ai", "northwind ai inc")
    assert await _resolve(ch, "Northwind_AI") == {"northwind_ai": ("northwindai", "variant")}
