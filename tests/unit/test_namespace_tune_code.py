"""namespace.tune's entity type drafts from code (`server.identity.app.namespace_tune_code`).

Drafts are made only when `sources` names "code", once every replica can store code
refs, from the repositories the caller can read; a name the namespace holds at any
status is never drafted. Each draft registers its name with code refs in id form, and
its reject sends the same description and refs. Each cause of drafting nothing is a
`skipped` line and a `code_skipped` reason. The SQL is test_domain_types_sql.py's.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import domain_types, memory_links
from server.code.app.repo_scope import Repository
from server.core import pg
from server.identity.api.models_namespace_tune import (
    NamespaceTuneInput,
    NamespaceTuneOutput,
    TuneEvidence,
)
from server.identity.app import code_refs
from server.identity.app import namespace_tune as tune
from server.identity.app import namespace_tune_code as ntc
from server.identity.app.namespace_tune_ontology import ontology_draft
from server.identity.domain.code_refs import split_stored, stored_ref
from server.memory.app.search import pg_validation
from server.memory.store import pg_memory

SHOP = Repository("a1b2c3d4e5", "acme/shop", "code-shop")
API = Repository("f6e5d4c3b2", "acme/api", "code-api")


def _row(name: str, kind: str, path: str, uses: int = 0, qn: str | None = None) -> dict[str, Any]:
    qn = qn or name
    return {
        "qualified_name": qn,
        "symbol_id": f"id:{path}:{qn}",
        "name": name,
        "kind": kind,
        "path": path,
        "uses": uses,
    }


class World:
    """What the code drafts read, as values a test changes."""

    def __init__(self) -> None:
        self.writable = True
        self.repos = [SHOP]
        self.unreadable: set[str] = set()
        self.entries: list[Any] = []
        self.heads = {SHOP.code_namespace: "abc", API.code_namespace: "def"}
        self.rows: dict[str, list[dict[str, Any]]] = {
            SHOP.code_namespace: [
                _row("customers", "table", "db/schema.sql"),
                _row("orders", "table", "db/schema.sql"),
                _row("Customer", "model", "prisma/schema.prisma"),
                _row("Customer", "class", "app/customer.py", uses=12),
                # Used from fewer than 5 places: machinery, not a domain type.
                _row("Helper", "class", "app/helper.py", uses=4),
            ],
            API.code_namespace: [_row("Invoice", "struct", "api/invoice.proto")],
        }
        self.cut: set[str] = set()
        self.docs: dict[str, str] = {
            "customers": "-- One row per paying customer. Kept for 7 years."
        }
        # Keys the reread finds gone, by qualified name; and new kinds.
        self.gone: set[str] = set()
        self.now_kind: dict[str, str] = {}
        self.fail: set[str] = set()
        self.reads: list[str] = []
        self.candidate_args: list[dict[str, Any]] = []
        self.reread_keys: list[list[tuple[str, str]]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def writable() -> bool:
            self.reads.append("writable")
            return self.writable

        async def namespace_repositories(org: str, ns: str) -> list[Repository]:
            self.reads.append("repositories")
            return self.repos

        async def readable_repo_ids(org: str, ids: Any) -> frozenset[str]:
            return frozenset(i for i in ids if i not in self.unreadable)

        async def readable_repository(org: str, *, repo: str, namespace: str) -> Any:
            found = next((r for r in (SHOP, API) if repo in (r.name, r.repo_id)), None)
            if found is None or found.repo_id in self.unreadable:
                return None
            return SimpleNamespace(repository=found)

        async def listed(inp: Any) -> Any:
            # Every status and kind of the namespace's own entries.
            assert (inp.status, inp.origin) == (None, "namespace")
            self.reads.append("ontology")
            return SimpleNamespace(entries=self.entries)

        async def indexed_head(org: str, ns: str) -> str:
            return self.heads.get(ns, "")

        async def candidates(org: str, cns: str, **kw: Any) -> tuple[list[dict[str, Any]], bool]:
            self.reads.append(f"candidates {cns}")
            self.candidate_args.append(kw)
            if cns in self.fail:
                raise RuntimeError("candidates")
            return [dict(r) for r in self.rows[cns]], cns in self.cut

        async def confirmed(org: str, cns: str, keys: Any) -> dict[tuple[str, str], dict[str, Any]]:
            self.reread_keys.append(list(keys))
            return {
                (q, s): {
                    "qualified_name": q,
                    "symbol_id": s,
                    "kind": self.now_kind.get(q) or _kind(self.rows[cns], q, s),
                    "path": s.split(":")[1],
                    "doc": self.docs.get(q, ""),
                }
                for q, s in keys
                if q not in self.gone
            }

        async def writers(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
            self.reads.append("writers")
            return [{"agent": "bot", "rows": 3, "total": 1, "total_rows": 3}]

        monkeypatch.setattr(code_refs, "code_refs_writable", writable)
        monkeypatch.setattr(code_refs, "namespace_repositories", namespace_repositories)
        monkeypatch.setattr(code_refs, "readable_repo_ids", readable_repo_ids)
        monkeypatch.setattr(ntc, "readable_repository", readable_repository)
        monkeypatch.setattr(ntc, "handle_namespace_list_ontology", listed)
        monkeypatch.setattr(memory_links, "indexed_head", indexed_head)
        monkeypatch.setattr(domain_types, "candidates", candidates)
        monkeypatch.setattr(domain_types, "confirmed", confirmed)
        monkeypatch.setattr(tune.store, "extraction_writers", writers)


def _kind(rows: list[dict[str, Any]], qn: str, sid: str) -> str:
    return next(r["kind"] for r in rows if (r["qualified_name"], r["symbol_id"]) == (qn, sid))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    w.install(monkeypatch)
    return w


async def _drafts(**kw: Any) -> tuple[list[Any], NamespaceTuneOutput, tune.TuneRun]:
    run = tune.TuneRun(NamespaceTuneInput(org="o", namespace="ns", **{"sources": ["code"], **kw}))
    out = NamespaceTuneOutput(org="o", namespace="ns", computed_at=tune.naive_utc_now())
    return await ntc.code_drafts(run, out), out, run


def _skips(out: NamespaceTuneOutput) -> list[tuple[str, str]]:
    return [(s.reason, s.repo) for s in out.code_skipped]


@pytest.mark.asyncio
async def test_a_draft_registers_its_name_with_code_refs_in_id_form(world: World) -> None:
    drafts, out, run = await _drafts()
    assert [d.proposed for d in drafts] == ["customer", "order"]
    customer = drafts[0]
    assert (customer.target, customer.current, customer.proposed) == (
        "namespace.ontology",
        "",
        "customer",
    )
    # The memory drafter's id space: one name is never drafted twice.
    assert customer.id == tune.proposal_id("namespace.ontology", "entity_type:customer")
    assert customer.title == "Register entity type customer from code"
    refs = [
        stored_ref(SHOP.repo_id, "prisma/schema.prisma", "Customer"),
        stored_ref(SHOP.repo_id, "db/schema.sql", "customers"),
        stored_ref(SHOP.repo_id, "app/customer.py", "Customer"),
    ]
    # The id form: the repository's id, so a ref names the repository it was drafted from.
    assert [split_stored(r) for r in refs][1] == (SHOP.repo_id, "db/schema.sql", "customers")
    args = {"org": "o", "namespace": "ns", "kind": "entity_type", "name": "customer"}
    description = "One row per paying customer."
    assert customer.apply.op == "namespace.register_ontology"
    assert customer.apply.args == {
        **args,
        "description": description,
        "status": "accepted",
        "code_refs": refs,
    }
    # A reject keeps what was drafted, so a restore from Structure brings it back.
    assert customer.reject is not None
    assert customer.reject.args == {
        **args,
        "description": description,
        "status": "tombstoned",
        "code_refs": refs,
    }
    assert customer.evidence.supporting_count == 3 and customer.evidence.supporting == []
    assert [(s.repo, s.kind, s.qualified_name, s.uses) for s in customer.evidence.code_symbols] == [
        ("acme/shop", "model", "Customer", 0),
        ("acme/shop", "table", "customers", 0),
        ("acme/shop", "class", "Customer", 12),
    ]
    assert customer.rationale == (
        "3 symbols name it: model Customer (prisma/schema.prisma), table customers "
        "(db/schema.sql), class Customer (app/customer.py); used from 12 places outside tests."
    )
    assert "definition" not in customer.rationale
    assert customer.limits.startswith("Drafted from names in the code index")
    # Code alone reads no memory row, so extraction's writers are not read.
    assert (customer.affected_agents, customer.affected_agents_total) == ([], None)
    assert out.code_skipped == [] and run.skipped == []


@pytest.mark.asyncio
async def test_a_draft_names_extractions_writers_when_memories_are_read_too(
    world: World,
) -> None:
    drafts, _, _ = await _drafts(sources=["memories", "code"])
    assert [(d.affected_agents, d.affected_agents_total) for d in drafts] == [(["bot"], 1)] * 2
    assert world.reads.count("writers") == 1


@pytest.mark.asyncio
async def test_a_common_word_drafted_from_a_table_is_code_only(world: World) -> None:
    drafts, _, _ = await _drafts()
    order = next(d for d in drafts if d.proposed == "order")
    assert order.evidence.code_only is True
    assert order.apply.args["description"] == "" and order.reject is not None
    assert order.reject.args["description"] == ""
    assert (
        order.rationale
        == "1 symbol names it: table orders (db/schema.sql); used from 0 places outside tests."
    )
    assert next(d for d in drafts if d.proposed == "customer").evidence.code_only is False


@pytest.mark.asyncio
async def test_memories_alone_read_no_code(world: World) -> None:
    drafts, out, _ = await _drafts(sources=["memories"])
    assert drafts == [] and world.reads == [] and out.code_skipped == []
    drafts, _, _ = await _drafts(max_code_proposals=0)
    assert drafts == [] and world.reads == []


@pytest.mark.asyncio
async def test_code_alone_skips_the_audit_and_the_memory_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a memory read ran")

    for name in ("handle_namespace_audit", "handle_namespace_guide_get", "document_drafts"):
        monkeypatch.setattr(tune, name, refused)
    for name in ("plain_tags", "writing_agents", "relation_verbs", "extraction_writers"):
        monkeypatch.setattr(tune.store, name, refused)
    # Under Postgres, no wait for the namespace's memory writes either.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", refused)
    monkeypatch.setattr(pg_memory, "barrier", refused)
    out = await tune.handle_namespace_tune(
        NamespaceTuneInput(org="o", namespace="ns", sources=["code"])
    )
    assert [p.proposed for p in out.proposals] == ["customer", "order"]
    assert out.skipped == []


@pytest.mark.asyncio
async def test_a_replica_that_cannot_store_refs_drafts_nothing(world: World) -> None:
    world.writable = False
    drafts, out, run = await _drafts()
    assert drafts == [] and world.reads == ["writable"]
    assert _skips(out) == [("rollout_incomplete", "")]
    assert run.skipped == ["code: rollout incomplete; drafts with code refs wait for every replica"]


@pytest.mark.asyncio
async def test_no_readable_repository_says_how_to_add_one(world: World) -> None:
    world.unreadable = {SHOP.repo_id}
    drafts, out, run = await _drafts()
    assert drafts == [] and _skips(out) == [("no_repository", "")]
    assert run.skipped == [
        "code: no repository is indexed for this namespace; add one with code.repo.add (Add "
        "repository on the Repositories page), or name one with code_repos=<owner/name>"
    ]


@pytest.mark.asyncio
async def test_named_repositories_replace_the_namespaces(world: World) -> None:
    drafts, out, run = await _drafts(code_repos=["acme/api", "acme/nope", API.repo_id])
    assert [d.proposed for d in drafts] == ["invoice"]
    (ref,) = drafts[0].apply.args["code_refs"]
    assert ref == stored_ref(API.repo_id, "api/invoice.proto", "Invoice")
    # A repository named twice is read once.
    assert world.reads.count(f"candidates {API.code_namespace}") == 1
    assert "repositories" not in world.reads
    assert _skips(out) == [("repository_unknown", "acme/nope")]
    assert run.skipped == ["code: repository acme/nope is unknown or not readable"]


@pytest.mark.asyncio
async def test_a_repository_not_indexed_yet_drafts_after_its_first_index(world: World) -> None:
    world.repos = [SHOP, API]
    world.heads[API.code_namespace] = ""
    drafts, out, run = await _drafts()
    assert [d.proposed for d in drafts] == ["customer", "order"]
    assert _skips(out) == [("not_indexed", "acme/api")]
    assert run.skipped == ["code: acme/api is not indexed yet; it drafts after its first index"]
    assert f"candidates {API.code_namespace}" not in world.reads


@pytest.mark.asyncio
async def test_a_namespace_whose_only_repository_is_not_indexed_says_only_that(
    world: World,
) -> None:
    world.heads[SHOP.code_namespace] = ""
    drafts, out, run = await _drafts()
    assert drafts == [] and _skips(out) == [("not_indexed", "acme/shop")]
    assert run.skipped == ["code: acme/shop is not indexed yet; it drafts after its first index"]


@pytest.mark.asyncio
async def test_a_failed_reread_is_skipped_and_not_said_to_qualify_for_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("reread")

    monkeypatch.setattr(domain_types, "confirmed", refused)
    drafts, out, run = await _drafts()
    assert drafts == [] and out.code_skipped == []
    assert run.skipped == ["code.acme/shop: RuntimeError"]


@pytest.mark.asyncio
async def test_a_failed_repository_read_is_skipped_and_the_others_draft(world: World) -> None:
    world.repos = [API, SHOP]
    world.fail = {API.code_namespace}
    drafts, out, run = await _drafts()
    assert [d.proposed for d in drafts] == ["customer", "order"]
    assert run.skipped == ["code.acme/api: RuntimeError"] and out.code_skipped == []


@pytest.mark.asyncio
async def test_the_candidate_cut_is_said(world: World) -> None:
    world.cut = {SHOP.code_namespace}
    _, out, run = await _drafts()
    assert run.skipped == [
        "code: acme/shop has more than 20000 candidate types; drafted from 20000 of them, "
        "schema types first"
    ]
    assert out.code_skipped == []


@pytest.mark.asyncio
async def test_the_reads_take_the_domain_taxonomy(world: World) -> None:
    await _drafts()
    (kw,) = world.candidate_args
    assert kw["kinds"] == (
        "table",
        "view",
        "model",
        "struct",
        "record",
        "class",
        "enum",
        "type",
        "interface",
    )
    assert kw["schema_kinds"] == ("table", "view", "model")
    assert kw["record_kinds"] == ("struct", "record")
    assert kw["schema_paths"] == r"\.(sql|proto|thrift|graphql|gql|prisma)$"
    assert kw["excluded_paths"].startswith(r"(^|/)(tests?|")


@pytest.mark.parametrize("status", ["accepted", "pending", "tombstoned"])
@pytest.mark.asyncio
async def test_a_name_registered_at_any_status_is_never_drafted(world: World, status: str) -> None:
    world.entries = [
        SimpleNamespace(kind="entity_type", name="Customers", status=status, aliases=[])
    ]
    drafts, _, _ = await _drafts()
    assert [d.proposed for d in drafts] == ["order"]


@pytest.mark.asyncio
async def test_a_pending_name_is_never_drafted(world: World) -> None:
    # Its Accept would overwrite the description and refs an admin gave it.
    world.entries = [
        SimpleNamespace(kind="entity_type", name="order", status="pending", aliases=[])
    ]
    drafts, _, _ = await _drafts()
    assert [d.proposed for d in drafts] == ["customer"]


@pytest.mark.asyncio
async def test_an_alias_or_another_kind_takes_the_name(world: World) -> None:
    world.entries = [
        SimpleNamespace(kind="entity_type", name="client", status="accepted", aliases=["Customer"]),
        SimpleNamespace(kind="relation_verb", name="orders", status="tombstoned", aliases=[]),
    ]
    drafts, _, _ = await _drafts()
    assert drafts == []


@pytest.mark.asyncio
async def test_every_name_taken_is_said(world: World) -> None:
    world.entries = [
        SimpleNamespace(kind="entity_type", name=n, status="accepted", aliases=[])
        for n in ("customer", "order")
    ]
    drafts, out, run = await _drafts()
    assert drafts == [] and _skips(out) == [("all_taken", "")]
    assert run.skipped == ["code: every candidate name is registered"]


@pytest.mark.asyncio
async def test_a_name_an_earlier_draft_of_this_read_holds_is_not_drafted_again(
    world: World,
) -> None:
    run = tune.TuneRun(NamespaceTuneInput(org="o", namespace="ns", sources=["memories", "code"]))
    out = NamespaceTuneOutput(org="o", namespace="ns", computed_at=tune.naive_utc_now())
    out.proposals = [
        ontology_draft(
            run,
            "entity_type",
            "customer",
            "",
            title="t",
            rationale="r",
            evidence=TuneEvidence(),
            limits="",
            refs=[],
        )
    ]
    drafts = await ntc.code_drafts(run, out)
    assert [d.proposed for d in drafts] == ["order"]


@pytest.mark.asyncio
async def test_no_qualifying_type_is_said_in_the_cards_words(world: World) -> None:
    world.rows[SHOP.code_namespace] = [_row("Helper", "class", "app/helper.py", uses=4)]
    drafts, out, run = await _drafts()
    assert drafts == [] and _skips(out) == [("none_qualify", "")]
    (line,) = run.skipped
    assert line == (
        "code: no domain type qualifies in acme/shop (tables, views, models, messages, or "
        "types used from 5 or more places outside tests)"
    )
    assert "definitions" not in line


@pytest.mark.asyncio
async def test_spare_groups_fill_the_places_the_reread_drops(world: World) -> None:
    world.rows[SHOP.code_namespace] = [
        _row(f"{w}s", "table", f"db/{i}.sql")
        for i, w in enumerate(["apple", "berry", "cherry", "grape", "lemon"])
    ]
    # The first group's only member is gone, the second's is now a function.
    world.gone = {"apples"}
    world.now_kind = {"berrys": "function"}
    drafts, _, _ = await _drafts(max_code_proposals=2)
    # Twice max_code_proposals groups are read again, and the first two left drafted.
    (keys,) = world.reread_keys
    assert sorted(q for q, _ in keys) == ["apples", "berrys", "cherrys", "grapes"]
    assert [d.proposed for d in drafts] == ["cherry", "grape"]


@pytest.mark.asyncio
async def test_a_reread_that_drops_every_member_drafts_nothing(world: World) -> None:
    world.gone = {"customers", "orders", "Customer"}
    drafts, out, _ = await _drafts()
    assert drafts == [] and _skips(out) == [("none_qualify", "")]


@pytest.mark.asyncio
async def test_a_member_moved_into_tests_leaves_its_group(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def moved(org: str, cns: str, keys: Any) -> dict[tuple[str, str], dict[str, Any]]:
        return {
            (q, s): {
                "kind": "table" if q != "Customer" else "model",
                "path": "tests/x.sql" if q == "customers" else s.split(":")[1],
                "doc": "",
            }
            for q, s in keys
        }

    monkeypatch.setattr(domain_types, "confirmed", moved)
    drafts, _, _ = await _drafts()
    customer = drafts[0]
    assert [s.qualified_name for s in customer.evidence.code_symbols] == ["Customer", "Customer"]
    assert customer.apply.args["description"] == ""
