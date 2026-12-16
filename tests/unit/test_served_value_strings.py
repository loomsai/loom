"""The value a read serves for a row of `loom.memory`, run on clickhouse-local over the
table's own definition with the settings the client sends (`JSON_STRINGS_AS_WRITTEN`).

The rows are stored with date inference on, as ClickHouse's default stores them: the JSON
column then holds a string that reads as a date as a Date and renders it in another
spelling. The served value is the stored text parsed as the column parses it, with its
strings kept."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.ch import JSON_STRINGS_AS_WRITTEN
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import past_time, sql
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.sql import SERVED_VALUE
from tests.unit import clickhouse_local as local

needs_clickhouse = pytest.mark.skipif(
    local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

DATES = {"day": "2024-1-1", "no_such_day": "2025-02-30", "padded": " 2024-01-01 ", "plain": "x"}
# An object in a writer's own spelling: two spaces, keys out of order, a whole float, a
# null member and an empty object. The JSON type's rendering keeps none of them.
AS_SPELLED = '{"whole": 1.0,  "day": "2024-1-1", "b": [1, 2], "a": {"none": null, "empty": {}}}'
# (the stored text, the text the JSON column was parsed from)
ROWS: dict[str, tuple[str, str]] = {
    "dates": (json.dumps(DATES), json.dumps(DATES)),
    "as spelled": (AS_SPELLED, AS_SPELLED),
    "shape": (
        json.dumps({"none": None, "empty": {}, "whole": 1.0, "items": [1, None]}),
        json.dumps({"none": None, "empty": {}, "whole": 1.0, "items": [1, None]}),
    ),
    "string beside an object": (json.dumps("a lesson"), json.dumps({"text": "a lesson"})),
    "unparsed text beside an object": ("{not json", json.dumps({"kept": 1})),
    "twice the same key": ('{"a": 1, "a": 2}', json.dumps({"a": 2})),
    "string": (json.dumps("2024-1-1"), "{}"),
    "raw text": ("{placeholder} is filled in later", "{}"),
    "object, empty column": (json.dumps(DATES), "{}"),
    # Strings the column spells otherwise: under a key that holds a dot, which the JSON
    # type reads as a path, inside arrays, and beside a text the JSON type refuses.
    "dotted keys": (
        '{"a.b": "2024-1-1", "c": {"d.e": "2024-2-2"}}',
        '{"a.b": "2024-1-1", "c": {"d.e": "2024-2-2"}}',
    ),
    "strings in arrays": (
        '{"days": ["2024-1-1", null], "rows": [{"day": "2024-2-2", "none": null}, {}]}',
        '{"days": ["2024-1-1", null], "rows": [{"day": "2024-2-2", "none": null}, {}]}',
    ),
    "twice the same key, a date": ('{"day": "x", "day": "2024-1-1"}', '{"day": "2024-1-1"}'),
    # A column that holds another object than the text, as a restore stores a payload's
    # `value` beside its `value_json`: a read serves the text's object.
    "another object in the column": ('{"a": "x", "n": 2}', '{"b": "y", "n": 1}'),
    "another number in the column": ('{"n": 2}', '{"n": 1}'),
    # What the column renders otherwise beside a date: an integer past 64 bits and a
    # boolean beside a string as strings, a boolean beside a number as a number, a float
    # from 2**53 up as an integer of its shortest digits, and an integer beside a float in
    # an array as a double.
    "renderings": (
        '{"big": 12345678901234567890123, "flags": [true, "x"], "bits": [true, 2], '
        '"wide": 1.8446744073709552e+19, "mixed": [9007199254740993, 0.5], "day": "2024-1-1"}',
        '{"big": 12345678901234567890123, "flags": [true, "x"], "bits": [true, 2], '
        '"wide": 1.8446744073709552e+19, "mixed": [9007199254740993, 0.5], "day": "2024-1-1"}',
    ),
}


def _stored(table: str, columns: str = "", values: str = "") -> tuple[list[str], dict[str, Any]]:
    """The statements that store `ROWS` in `loom.<table>` and set the session as the
    client sets it, and the parameters they bind."""
    inserts = [
        f"INSERT INTO loom.{table} (org, namespace, agent, memory_key, value, value_json{columns}) "
        f"VALUES ('o', 'n', 'a', {{k{i}:String}}, {{v{i}:String}}, {{j{i}:String}}{values})"
        for i in range(len(ROWS))
    ]
    params: dict[str, Any] = {}
    for i, (key, (value, column)) in enumerate(ROWS.items()):
        params |= {f"k{i}": key, f"v{i}": value, f"j{i}": column}
    as_written = ", ".join(f"{name} = {on}" for name, on in JSON_STRINGS_AS_WRITTEN.items())
    return [local.ddl(table), *inserts, f"SET {as_written}"], params


def _run(select: str) -> dict[str, dict[str, Any]]:
    """The rows `select` returns over `ROWS`, by key."""
    setup, params = _stored("memory")
    return {r["memory_key"]: r for r in local.run(setup, select, params)}


def _read() -> dict[str, dict[str, Any]]:
    return _run(
        f"SELECT memory_key, {SERVED_VALUE} AS served, toString(value_json) AS column, "
        "value AS text FROM loom.memory ORDER BY memory_key"
    )


@needs_clickhouse
def test_an_object_is_served_from_its_text_with_its_strings_as_written() -> None:
    """Fails when a read serves the JSON column of a row whose text is an object: the
    column renders `2024-1-1` as `2024-01-01` and `2025-02-30` as `2025-03-02`."""
    row = _read()["dates"]
    assert json.loads(row["column"]) != DATES, "the row is not stored with inference on"
    assert json.loads(row["served"]) == DATES


@needs_clickhouse
def test_what_the_json_type_drops_is_served_as_the_column_renders_it() -> None:
    """Fails when the read of an object's text changes more than its strings: a row with
    no date-like string is served byte for byte as its column renders it, so its served
    hash is the one a build that reads the column serves."""
    row = _read()["shape"]
    assert row["served"] == row["column"]
    assert json.loads(row["served"]) == {"whole": 1, "items": [1, None]}


@needs_clickhouse
def test_a_row_whose_text_is_no_object_is_served_as_before() -> None:
    """Fails when a text the JSON type refuses fails the read (a plain cast raises), when
    an object kept beside a string value is no longer served, or when a value that is no
    object is served as anything but its stored text."""
    rows = _read()
    for key in (
        "string beside an object",
        "unparsed text beside an object",
        "twice the same key",
        "twice the same key, a date",
    ):
        assert rows[key]["served"] == rows[key]["column"], key
    for key in ("string", "raw text", "object, empty column"):
        assert rows[key]["served"] == rows[key]["text"], key


@needs_clickhouse
def test_the_text_a_carried_version_copies_keeps_the_strings_as_written() -> None:
    """Fails when the text the FINAL projection hands a version written without a new
    value (`value_text`) holds a string of a row stored with date inference on in
    ClickHouse's spelling: a lock or a delete would then store that spelling as the
    row's text."""
    row = _run(
        "SELECT memory_key, value, value_text, value_json "
        f"FROM ({sql._MEMORY_FINAL_PROJECTION}) ORDER BY memory_key"
    )["dates"]
    assert json.loads(row["value_json"]) != DATES, "the row is not stored with inference on"
    assert json.loads(row["value"]) == DATES
    assert json.loads(row["value_text"]) == DATES


@needs_clickhouse
def test_the_final_projection_hands_a_carried_version_the_stored_bytes() -> None:
    """Fails when `value_text` of the FINAL projection is the served value: a bare
    `value` beside the alias `value` reads the alias, and a lock, a verification or a
    delete would store that rendering (other spacing and key order, `1.0` as `1`, no
    null member, a string value as the object kept beside it) as the row's text."""
    rows = _run(
        "SELECT memory_key, value, value_text "
        f"FROM ({sql._MEMORY_FINAL_PROJECTION}) ORDER BY memory_key"
    )
    assert {key: row["value_text"] for key, row in rows.items()} == {
        key: text for key, (text, _) in ROWS.items()
    }
    # The value served beside it is the rendering, so the two columns differ.
    assert rows["as spelled"]["value"] == '{"b":[1,2],"day":"2024-1-1","whole":1}'
    assert rows["string"]["value"] == rows["string"]["value_text"] == json.dumps("2024-1-1")


class _Stored(local.LocalCH):
    """`ROWS` in `loom.<table>`, stored as `_stored` stores them."""

    def __init__(self, table: str, columns: str = "", values: str = "") -> None:
        setup, self.stored = _stored(table, columns, values)
        super().__init__(*setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return local.run(self.setup, sql, self.stored | (params or {}))


class _History(_Stored):
    """`ROWS` as version 7 of each key in `loom.memory_versions`."""

    def __init__(self) -> None:
        super().__init__("memory_versions", ", user_id, session_id, version", ", '-', '-', 7")


@needs_clickhouse
async def test_a_value_cap_measures_the_stored_text() -> None:
    """Fails when the cap of `memory_rows_by_identity_keys` measures the served value: a
    bare `value` in the WHERE of the FINAL projection reads the alias, so a head whose
    text is over the cap and whose rendering is under it comes back carrying that text."""
    cap = 40
    text, _ = ROWS["as spelled"]
    assert len('{"b":[1,2],"day":"2024-1-1","whole":1}') <= cap < len(text)
    ch = _Stored("memory", ", user_id, session_id", ", '-', '-'")
    keys = [("o", "n", "a", "-", "-", key) for key in ROWS]
    heads = await memory_rows_by_identity_keys(keys, ch=ch, max_value_chars=cap)
    assert {key[5]: head.value_text for key, head in heads.items()} == {
        key: text for key, (text, _) in ROWS.items() if len(text) <= cap
    }


@needs_clickhouse
async def test_a_read_of_the_history_hands_the_stored_bytes() -> None:
    """Fails when a past-time read of a version (the versions at a bound, the versions
    a caller names, whole versions by key and version) carries the served value as
    `value_text`: a version copied from the history would store the rendering as its
    text. A version the caller did not name carries no text."""
    ch = _History()
    ids = [("a", "-", "-", key) for key in ROWS]
    named = [(key, 7) for key in ids if key[3] != "dates"]
    reads = {
        "versions_at": {
            key: versions[0]
            for key, versions in (
                await past_time.versions_at("o", "n", ids, 9, scope=WHOLE_NAMESPACE, ch=ch)
            ).items()
        },
        "versions_naming": {
            key: versions[0]
            for key, versions in (
                await past_time.versions_naming("o", "n", named, 9, scope=WHOLE_NAMESPACE, ch=ch)
            ).items()
        },
        "version_rows": {
            key: row
            for (key, _), row in (
                await past_time.version_rows(
                    "o", "n", [(key, 7) for key in ids], scope=WHOLE_NAMESPACE, ch=ch
                )
            ).items()
        },
    }
    stored = {key: ROWS[key[3]][0] for key in ids}
    for read, rows in reads.items():
        asked = named if read == "versions_naming" else [(key, 7) for key in ids]
        assert {key: row.value_text for key, row in rows.items()} == {
            key: stored[key] for key, _ in asked
        }, read
        assert rows[("a", "-", "-", "as spelled")].value == json.loads(
            '{"b":[1,2],"day":"2024-1-1","whole":1}'
        ), read
    unnamed = await past_time.versions_naming(
        "o", "n", [(("a", "-", "-", "dates"), 0)], 9, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [row.value_text for row in unnamed[("a", "-", "-", "dates")]] == [""]


def test_the_final_projection_serves_the_value_these_cases_read() -> None:
    """Fails when the FINAL projection serves another expression than the one above."""
    assert sql.SERVED_VALUE in sql._MEMORY_FINAL_PROJECTION
