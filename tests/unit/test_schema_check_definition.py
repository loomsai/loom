"""The rules a schema-check declaration passes and the form it is stored in
(`server.knowledge.domain.schema_checks`): no I/O."""

from __future__ import annotations

import json

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import schema_checks as rules

ALLOWED = ["sales", "ops"]


def refusal(objects: list[tuple[str, str, str, str]]) -> str:
    with pytest.raises(ValidationError) as refused:
        rules.canonical(objects, ALLOWED)
    return str(refused.value)


def test_a_database_outside_the_allowlist_is_refused() -> None:
    """Fails when a check can name a database the registration does not list."""
    said = refusal([("sales", "orders", "id", ""), ("finance", "ledger", "id", "")])
    assert said == "objects[1].database: finance is not a database of the source"


@pytest.mark.parametrize("name", ["or`ders", "sales.orders", "", "1st", "a b", "orders\n", "é"])
def test_a_name_with_a_backtick_or_a_dot_is_refused(name: str) -> None:
    """Fails when the pattern is not applied to the whole of each name: a name that
    needs quoting could be read as two."""
    assert refusal([("sales", name, "id", "")]).startswith("objects[0].table: a name is")
    assert refusal([("sales", "orders", name, "")]).startswith("objects[0].column: a name is")
    assert refusal([(name, "orders", "id", "")]).startswith("objects[0].database: a name is")


def test_a_name_of_128_characters_is_accepted_and_one_of_129_refused() -> None:
    """Fails when the length bound of a name moves."""
    [stored] = rules.canonical([("sales", "t" * 128, "c" * 128, "")], ALLOWED)
    assert (stored.table, stored.column) == ("t" * 128, "c" * 128)
    assert refusal([("sales", "t" * 129, "id", "")]).startswith("objects[0].table: a name is")


def test_the_21st_table_and_the_201st_column_are_refused() -> None:
    """Fails when either bound is not applied; 20 tables and 200 columns pass."""
    twenty = [("sales", f"t{i}", "id", "") for i in range(20)]
    assert len(rules.canonical(twenty, ALLOWED)) == 20
    said = refusal([*twenty, ("ops", "t0", "id", "")])
    assert said == "objects[20].table: at most 20 tables in one check"
    two_hundred = [("sales", "orders", f"c{i}", "") for i in range(200)]
    assert len(rules.canonical(two_hundred, ALLOWED)) == 200
    assert refusal([*two_hundred, ("sales", "orders", "c200", "")]) == (
        "objects: at most 200 entries"
    )


def test_a_type_over_128_characters_is_refused() -> None:
    """Fails when a declared type has no length bound; 128 characters pass."""
    exact = "Enum8(" + "x" * 121 + ")"
    assert len(exact) == 128
    [stored] = rules.canonical([("sales", "orders", "id", exact)], ALLOWED)
    assert stored.type == exact
    assert refusal([("sales", "orders", "id", exact + "x")]) == (
        "objects[0].type: at most 128 characters"
    )


def test_a_column_declared_twice_is_refused() -> None:
    """Fails when two entries can declare one column, with types that disagree."""
    said = refusal([("sales", "orders", "id", "UInt"), ("sales", "orders", "id", "String")])
    assert said == "objects[1].column: sales.orders.id is declared twice"


def test_a_declared_nullable_type_is_stored_unwrapped() -> None:
    """Fails when a declared `Nullable(String)` is kept: a live `Nullable(String)` is
    compared unwrapped and would never match it."""
    stored = rules.canonical(
        [
            ("sales", "orders", "a", " Nullable(String) "),
            ("sales", "orders", "b", "LowCardinality(Nullable(String))"),
            ("sales", "orders", "c", "Array(Nullable(String))"),
            ("sales", "orders", "d", ""),
        ],
        ALLOWED,
    )
    assert [o.type for o in stored] == ["String", "String", "Array(Nullable(String))", ""]


def test_the_same_objects_in_another_order_are_one_definition() -> None:
    """Fails when the stored text depends on the order sent, so a repeat of a
    definition would write a second row."""
    sent = [
        ("sales", "orders", "total", "Float"),
        ("ops", "runs", "id", "UUID"),
        ("sales", "orders", "id", ""),
        ("sales", "customers", "name", "String"),
    ]
    stored = rules.encode(rules.canonical(sent, ALLOWED))
    assert stored == rules.encode(rules.canonical(list(reversed(sent)), ALLOWED))
    assert stored == (
        '[{"database":"ops","table":"runs","column":"id","type":"UUID"},'
        '{"database":"sales","table":"customers","column":"name","type":"String"},'
        '{"database":"sales","table":"orders","column":"id","type":""},'
        '{"database":"sales","table":"orders","column":"total","type":"Float"}]'
    )
    assert [list(o) for o in json.loads(stored)] == [["database", "table", "column", "type"]] * 4
