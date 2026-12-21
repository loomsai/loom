"""Which code definitions draft an entity type, under which name, grouped and ranked how,
and the description a doc comment gives (`server.identity.domain.code_drafts`)."""

from __future__ import annotations

import math
import re
from dataclasses import replace

import pytest

from server.identity.domain import code_drafts as cd
from server.identity.domain.code_refs import parse_ref, stored_ref
from server.identity.domain.vocabulary import CODE_REFS_MAX, DESCRIPTION_CHARS


def _c(
    name: str,
    kind: str = "table",
    path: str = "db/schema.sql",
    uses: int = 0,
    repo_id: str = "r1",
    qualified_name: str | None = None,
) -> cd.Candidate:
    return cd.Candidate(
        symbol_id=f"{repo_id}:{path}:{name}",
        kind=kind,
        name=name,
        qualified_name=qualified_name or name,
        path=path,
        uses=uses,
        repo_id=repo_id,
        repo_name="acme/shop",
    )


@pytest.mark.parametrize(
    ("symbol", "name"),
    [
        ("customers", "customer"),
        ("Customer", "customer"),
        ("CustomerAccount", "customer_account"),
        ("customer_accounts", "customer_account"),
        ("HTTPRoute", "http_route"),
        ("orders", "order"),
    ],
)
def test_a_definition_drafts_its_folded_name(symbol: str, name: str) -> None:
    assert cd.draft_name(symbol) == name


@pytest.mark.parametrize(
    "symbol",
    [
        "UserConfig",
        "HttpClient",
        "ParseError",
        "BaseModel",
        "AbstractOrder",
        "TestCase",
        "MockOrder",
        "_private",
        "Order_Test",
    ],
)
def test_an_infrastructure_name_drafts_nothing(symbol: str) -> None:
    assert cd.draft_name(symbol) is None


def test_a_name_that_folds_to_nothing_or_past_200_characters_drafts_nothing() -> None:
    assert cd.draft_name("___") is None
    assert cd.draft_name("a" * 201) is None
    assert cd.draft_name("a" * 200) == "a" * 200


@pytest.mark.parametrize(
    "path",
    [
        "tests/models.py",
        "src/test/Order.java",
        "pkg/__tests__/order.ts",
        "spec/order.rb",
        "internal/testdata/schema.sql",
        "app/fixtures/order.py",
        "vendor/lib/order.go",
        "third_party/x/order.h",
        "web/node_modules/a/order.ts",
        "api/gen/order.go",
        "api/generated/order.ts",
        "build/order.py",
        "dist/order.js",
        "order_test.go",
        "web/order.test.ts",
        "web/order.spec.ts",
        "test_order.py",
        "api/order.pb.go",
        "api/order_pb2.py",
        "api/order_pb2_grpc.py",
        "web/order.generated.ts",
        "app/order.g.dart",
    ],
)
def test_tests_vendored_and_generated_paths_never_qualify(path: str) -> None:
    assert re.search(cd.EXCLUDED_PATHS, path)
    assert not cd.qualifies(_c("Order", kind="table", path=path))


@pytest.mark.parametrize(
    "path", ["db/schema.sql", "src/orders/model.py", "latest/order.go", "contest/order.py"]
)
def test_other_paths_are_not_excluded(path: str) -> None:
    assert not re.search(cd.EXCLUDED_PATHS, path)


@pytest.mark.parametrize(
    ("kind", "path", "uses", "weight"),
    [
        ("table", "db/schema.sql", 0, 3.0),
        ("view", "db/views.sql", 0, 3.0),
        ("model", "prisma/schema.prisma", 0, 3.0),
        ("model", "models/orders.yml", 0, 3.0),
        # A proto message, Thrift struct or GraphQL type is a schema type by its file.
        ("struct", "api/order.proto", 0, 3.0),
        ("enum", "api/order.proto", 0, 3.0),
        ("type", "api/schema.graphql", 0, 3.0),
        ("struct", "src/order.rs", 0, 2.0),
        ("record", "src/Order.java", 0, 2.0),
        ("class", "src/order.py", 5, 1.0),
        ("enum", "src/status.ts", 9, 1.0),
        ("interface", "src/order.ts", 5, 1.0),
        ("type", "src/order.ts", 5, 1.0),
        # A class, enum, type or interface fewer than five definitions use is machinery.
        ("class", "src/order.py", 4, 0.0),
        ("enum", "src/status.ts", 0, 0.0),
        ("function", "src/order.py", 50, 0.0),
        ("function", "db/schema.sql", 0, 0.0),
    ],
)
def test_weights(kind: str, path: str, uses: int, weight: float) -> None:
    assert cd.weight(_c("Order", kind=kind, path=path, uses=uses)) == weight
    assert cd.qualifies(_c("Order", kind=kind, path=path, uses=uses)) is (weight > 0)


def test_a_ref_that_would_not_parse_back_does_not_qualify() -> None:
    good = _c("Order", path="db/orders.sql", qualified_name="public.orders")
    ref = parse_ref(stored_ref(good.repo_id, good.path, good.qualified_name))
    assert (ref.path, ref.symbol) == ("db/orders.sql", "public.orders")
    assert cd.qualifies(good)
    assert not cd.qualifies(replace(good, path="db/a#b.sql"))
    assert not cd.qualifies(replace(good, path="db/" + "a" * 1200 + ".sql"))


def test_definitions_group_by_drafted_name_schema_first() -> None:
    table = _c("customers", kind="table", path="db/migrations/001.sql")
    model = _c("Customer", kind="model", path="prisma/schema.prisma")
    message = _c("Customer", kind="struct", path="api/customer.proto")
    cls = _c("Customer", kind="class", path="app/customer.py", uses=40)
    groups = cd.group([cls, message, table, model], taken=frozenset())
    assert [g.name for g in groups] == ["customer"]
    (g,) = groups
    # Weight first, then uses, then path descending.
    assert g.members == (model, table, message, cls)
    # The score is the best member's, which the most-used class can be.
    assert g.score == max(3.0, math.log2(2 + 40))


def test_groups_rank_by_best_member_then_name() -> None:
    groups = cd.group(
        [
            _c("Widget", kind="class", path="app/widget.py", uses=1000),
            _c("invoices", kind="table"),
            _c("accounts", kind="table"),
            _c("Shipment", kind="struct", path="src/shipment.rs"),
        ],
        taken=frozenset(),
    )
    assert [(g.name, g.score) for g in groups] == [
        ("widget", math.log2(1002)),
        ("account", 3.0),
        ("invoice", 3.0),
        ("shipment", 2.0),
    ]


def test_the_order_is_the_same_whatever_order_the_reads_return() -> None:
    words = ["apple", "berry", "cherry", "grape", "lemon", "mango"]
    cands = [_c(f"{w}s", path=f"db/{i % 3}.sql") for i, w in enumerate(words)] + [
        _c("apples", path="db/9.sql"),
        _c("apples", path="db/9.sql", repo_id="r2"),
    ]
    first = cd.group(cands, taken=frozenset())
    assert cd.group(list(reversed(cands)), taken=frozenset()) == first
    # Equal scores rank by name; equal members by path, then repository, descending.
    assert [g.name for g in first] == words
    assert [(m.repo_id, m.path) for m in first[0].members] == [
        ("r2", "db/9.sql"),
        ("r1", "db/9.sql"),
        ("r1", "db/0.sql"),
    ]


def test_a_group_keeps_two_members_a_file_and_eight_in_all() -> None:
    same_file = [
        _c("orders", qualified_name=f"s{i}.orders", path="db/schema.sql") for i in range(4)
    ]
    others = [_c("Order", kind="struct", path=f"src/o{i}.rs") for i in range(10)]
    (g,) = cd.group(same_file + others, taken=frozenset())
    assert len(g.members) == CODE_REFS_MAX
    assert sum(m.path == "db/schema.sql" for m in g.members) == cd.SAME_FILE_MAX
    # The same path in another repository is another file.
    (g2,) = cd.group(same_file[:2] + [replace(same_file[2], repo_id="r2")], taken=frozenset())
    assert len(g2.members) == 3


def test_a_taken_name_is_never_drafted() -> None:
    groups = cd.group(
        [_c("customers"), _c("orders"), _c("Order", kind="struct", path="a.rs")], taken={"order"}
    )
    assert [g.name for g in groups] == ["customer"]


def test_nothing_qualifying_groups_to_nothing() -> None:
    assert (
        cd.group(
            [_c("Helper", kind="class", path="a.py", uses=1), _c("orders", path="tests/x.sql")],
            taken=frozenset(),
        )
        == []
    )


@pytest.mark.parametrize(
    ("doc", "sentence"),
    [
        (
            "/** A customer who has placed an order. More text. */",
            "A customer who has placed an order.",
        ),
        ("/// An invoice line.\n/// Second sentence.", "An invoice line."),
        ('"""A shipment.\n\n    Carries parcels.\n    """', "A shipment."),
        ("# One row per order.", "One row per order."),
        ("-- The account table", "The account table"),
        ("/*\n * A refund\n * for a charge. Then more.\n */", "A refund for a charge."),
        ("// Version 1.2 of the order format", "Version 1.2 of the order format"),
        ("", ""),
        ("/** Le client résilié. */", ""),
        ("/** A tab\there. */", "A tab here."),
    ],
)
def test_the_first_sentence_of_a_doc_comment(doc: str, sentence: str) -> None:
    assert cd.first_sentence(doc) == sentence


def test_a_long_first_sentence_is_cut_at_a_word_boundary() -> None:
    words = " ".join(["word"] * 60)
    out = cd.first_sentence(f"// {words}")
    assert len(out) <= DESCRIPTION_CHARS and out.endswith("word") and words.startswith(out)
    assert cd.first_sentence("// " + "x" * 300) == "x" * DESCRIPTION_CHARS
