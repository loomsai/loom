"""namespace.tune's drafts from code over a repository indexed in this process: a SQL
table, a Prisma model, a proto message, an enum and a class used from five places each
draft an entity type with code refs in id form, which register as drafted, accepted or
rejected; a class used less, a test file's class and a name already registered draft
nothing. The use-count and by-key reads prune by the sort key."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("tunecode")
FILES = {
    "db/schema.sql": "CREATE TABLE customers (\n  id BIGINT PRIMARY KEY,\n  name TEXT\n);\n",
    "prisma/schema.prisma": "/// A placed order.\nmodel Order {\n  id Int @id\n  total Int\n}\n",
    "proto/invoice.proto": 'syntax = "proto3";\n\nmessage Invoice {\n  int64 id = 1;\n}\n',
    "app/status.ts": "/** Where a shipment is. */\nexport enum ShipmentStatus {\n  Packed,\n  Sent,\n}\n",
    "app/ledger.py": (
        "class Ledger:\n"
        '    """The books a payment is posted to. Kept per account."""\n\n'
        "    def post(self):\n"
        "        return 1\n\n\n"
        "class Helper:\n"
        "    def run(self):\n"
        "        return 2\n"
    ),
    # A test's class: its path is outside the drafts, however much it is used.
    "tests/test_ledger.py": "class Refund:\n    pass\n",
    "app/helped.py": "from app.ledger import Helper\n\n\ndef helped():\n    return Helper().run()\n",
    **{
        f"app/use_{i}.py": (
            f"from app.ledger import Ledger\n\n\ndef use_{i}():\n    return Ledger().post()\n"
        )
        for i in range(5)
    },
    **{
        f"app/ship_{i}.ts": (
            "import { ShipmentStatus } from './status';\n\n"
            f"export function ship{i}(s: ShipmentStatus): ShipmentStatus {{\n  return s;\n}}\n"
        )
        for i in range(5)
    },
}


@dataclasses.dataclass
class _Indexed:
    trunk: str  # the repository's code namespace
    name: str  # owner/name
    rid: str  # its id


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Indexed]:
    """acme/shop-<tag> registered with FILES indexed at its head."""
    from server.auth import machines
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    name, remote = f"acme/shop-{tag}", f"https://github.com/acme/shop-{tag}.git"
    repo = Repo(tmp_path / "shop")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-shop-{tag}",
        repo=name,
        git_dir=str(repo.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    # A SQL file's tables are symbols only as statement records.
    monkeypatch.setattr(settings, "code_sql_statement_records", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def fleet_at_cached(_migration: int) -> bool:
        return True

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    # This process is no replica of a fleet: the rollout gate is the unit tests'.
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    head = repo.commit(dict(FILES))
    await index_commit(ORG, cfg.namespace, repo, head, list(FILES))
    yield _Indexed(cfg.namespace, name, repo_tag(remote).removeprefix("repo:"))
    set_registry_repos([], frozenset())


@contextlib.contextmanager
def _admin(*namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a person's admin token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _tune(ns: str, repo: str) -> Any:
    from server.identity.api.models_namespace_tune import NamespaceTuneInput
    from server.identity.app.namespace_tune import handle_namespace_tune

    return await handle_namespace_tune(
        NamespaceTuneInput(org=ORG, namespace=ns, sources=["code"], code_repos=[repo])
    )


async def test_the_domain_types_draft_entity_types_with_refs_that_register(
    indexed: _Indexed, ch_client: Any
) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    ns = f"tunecode-{uuid.uuid4().hex[:8]}"
    with _admin(ns, indexed.trunk):
        out = await _tune(ns, indexed.name)
    assert out.skipped == [] and out.code_skipped == []
    drafts = {p.proposed: p for p in out.proposals}
    # Schema types first (a table, a model, a proto message), by name; then the enum and
    # the class each used from five places. Helper is used from one, Refund from a test.
    assert list(drafts) == ["customer", "invoice", "order", "ledger", "shipment_status"]
    symbols = {
        name: [(s.repo, s.path, s.qualified_name, s.kind, s.uses) for s in p.evidence.code_symbols]
        for name, p in drafts.items()
    }
    assert symbols == {
        "customer": [(indexed.name, "db/schema.sql", "db.schema::customers", "table", 0)],
        "invoice": [(indexed.name, "proto/invoice.proto", "proto.invoice::Invoice", "struct", 0)],
        "order": [(indexed.name, "prisma/schema.prisma", "prisma.schema::Order", "model", 0)],
        "ledger": [(indexed.name, "app/ledger.py", "app.ledger::Ledger", "class", 5)],
        "shipment_status": [
            (indexed.name, "app/status.ts", "app.status::ShipmentStatus", "enum", 5)
        ],
    }
    ledger = drafts["ledger"]
    args = {
        "org": ORG,
        "namespace": ns,
        "kind": "entity_type",
        "name": "ledger",
        "description": "The books a payment is posted to.",
        "code_refs": [f"{indexed.rid}:app/ledger.py#app.ledger::Ledger"],
    }
    assert ledger.apply.args == {**args, "status": "accepted"}
    assert ledger.reject is not None and ledger.reject.args == {**args, "status": "tombstoned"}
    assert drafts["order"].apply.args["description"] == "A placed order."
    assert drafts["shipment_status"].apply.args["description"] == "Where a shipment is."
    assert drafts["customer"].apply.args["description"] == ""
    # `order` is a common word, held to code form until it has an alias of two words.
    assert [p.proposed for p in out.proposals if p.evidence.code_only] == ["order"]

    # Every lane's drafted refs resolve, in id form, as the register stores them, on an
    # accept and on a reject: a SQL table, a Prisma model, a proto message and a class.
    sent = [
        drafts["ledger"].apply,
        drafts["customer"].apply,
        drafts["order"].apply,
        drafts["invoice"].reject,
    ]
    with _admin(ns, indexed.trunk):
        registered = [
            await handle_namespace_register_ontology(NamespaceRegisterOntologyInput(**a.args))
            for a in sent
            if a is not None
        ]
        again = await _tune(ns, indexed.name)
    assert [(r.entry.name, r.entry.status) for r in registered] == [
        ("ledger", "accepted"),
        ("customer", "accepted"),
        ("order", "accepted"),
        ("invoice", "tombstoned"),
    ]
    assert [r.entry.code_refs_declared for r in registered] == [
        a.args["code_refs"] for a in sent if a is not None
    ]
    assert [r.entry.code_refs for r in registered] == [
        [f"{indexed.name}:app/ledger.py#app.ledger::Ledger"],
        [f"{indexed.name}:db/schema.sql#db.schema::customers"],
        [f"{indexed.name}:prisma/schema.prisma#prisma.schema::Order"],
        [f"{indexed.name}:proto/invoice.proto#proto.invoice::Invoice"],
    ]
    # A name registered at any status is not drafted again.
    assert [p.proposed for p in again.proposals] == ["shipment_status"]


class _Recorded:
    """A client that keeps each statement and its parameters it runs."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.sent.append((sql, params))
        return list(await self._ch.query_all(sql, params, **kw))


def _key_condition(plan: list[dict[str, Any]]) -> str:
    """The condition of the PrimaryKey index in an `EXPLAIN indexes = 1` plan: what the
    read prunes granules by."""
    lines = [str(next(iter(r.values()))).strip() for r in plan]
    start = lines.index("PrimaryKey")
    return next(line for line in lines[start:] if line.startswith("Condition:"))


async def test_the_use_counts_and_the_key_read_prune_by_the_sort_key(indexed: _Indexed) -> None:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.identity.domain import code_drafts

    ch = get_client()
    recorded = _Recorded(ch)
    repo = CodeRepo(recorded)  # type: ignore[arg-type]
    found = await CodeRepo().type_candidates(
        ORG,
        indexed.trunk,
        kinds=code_drafts.KINDS,
        schema_kinds=code_drafts.SCHEMA_KINDS,
        schema_paths=code_drafts.SCHEMA_FILES.pattern,
        record_kinds=code_drafts.RECORD_KINDS,
        excluded_paths=code_drafts.EXCLUDED_PATHS,
        limit=100,
    )
    await repo.use_counts(
        ORG,
        indexed.trunk,
        [str(r["symbol_id"]) for r in found],
        excluded_paths=code_drafts.EXCLUDED_PATHS,
    )
    await repo.type_rows_by_key(
        ORG, indexed.trunk, [(str(r["qualified_name"]), str(r["symbol_id"])) for r in found]
    )
    (uses_sql, uses_params), (keys_sql, keys_params) = recorded.sent
    uses = _key_condition(await ch.query_all(f"EXPLAIN indexes = 1 {uses_sql}", uses_params))
    keys = _key_condition(await ch.query_all(f"EXPLAIN indexes = 1 {keys_sql}", keys_params))
    assert "(to_symbol_id in " in uses, uses
    assert "((qualified_name, symbol_id) in " in keys, keys
