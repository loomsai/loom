"""The parity recording and id-map readers: each refusal names the file, the line and the
field, never query text; unknown keys are ignored so a newer recorder's file still reads."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loom.parity import recording
from loom.parity.recording import RecordingError, read_id_map, read_recording

SENTINEL = "quarterly figures for the private board meeting"
HEADER = "baseline_id,address,namespace,state,reason\n"


def line(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "query_id": "q1",
        "class": "semantic",
        "query": SENTINEL,
        "namespace": "docs",
        "recorded_at": "2026-11-02T10:00:00+01:00",
        "ranked": [{"id": "q1-a", "link": "https://baseline.example.test/q1-a"}],
    }
    base.update(fields)
    return {k: v for k, v in base.items() if v is not None}


def write(tmp_path: Path, *lines: dict[str, Any] | str) -> Path:
    path = tmp_path / "recording.jsonl"
    text = [x if isinstance(x, str) else json.dumps(x) for x in lines]
    path.write_text("\n".join(text) + "\n")
    return path


def refusal(path: Path) -> str:
    with pytest.raises(RecordingError) as e:
        read_recording(path)
    return str(e.value)


def test_a_line_reads_into_a_query() -> None:
    path = Path(__file__).parent / "fixtures" / "parity" / "recording.jsonl"
    rec = read_recording(path)
    assert len(rec.queries) == 24
    c2 = next(q for q in rec.queries if q.query_id == "c2")
    assert c2.namespaces == ("chat", "chat-old")
    m3 = next(q for q in rec.queries if q.query_id == "m3")
    assert m3.waived == frozenset({"m3-c"}) and m3.identifiers == ("q-88",)
    w2 = next(q for q in rec.queries if q.query_id == "w2")
    assert [h.exists for h in w2.ranked] == [None, None, False]


def test_times_read_in_utc_and_unknown_keys_are_ignored(tmp_path: Path) -> None:
    rec = read_recording(write(tmp_path, "", line(recorder_build="7.1", extra={"a": 1}), "  "))
    (q,) = rec.queries
    assert q.recorded_at == datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    assert q.principal == "" and q.filters == {} and q.identifiers == ()
    assert len(rec.sha256) == 64


@pytest.mark.parametrize(
    ("fields", "names"),
    [
        ({"kind": "check"}, "kind 'check' is not one this replay reads"),
        ({"query_id": "has space"}, "query_id"),
        ({"query_id": None}, "query_id"),
        ({"class": "other"}, "class 'other'"),
        ({"query": ""}, "query has 0 characters"),
        ({"query": "x" * 8001}, "query has 8001 characters"),
        ({"namespaces": ["docs"]}, "exactly one of namespace and namespaces"),
        ({"namespace": None}, "exactly one of namespace and namespaces"),
        ({"namespace": None, "namespaces": ["a", "a"]}, "distinct"),
        ({"namespace": None, "namespaces": [f"n{i}" for i in range(17)]}, "namespaces"),
        ({"principal": "a b"}, "principal"),
        ({"principal": "default"}, "principal 'default'"),
        ({"principal": "reference"}, "principal 'reference'"),
        ({"recorded_at": "2026-11-02T10:00:00"}, "recorded_at"),
        ({"recorded_at": "yesterday"}, "recorded_at"),
        ({"filters": ["tags"]}, "filters"),
        ({"identifiers": ["x"] * 17}, "identifiers"),
        ({"identifiers": ["x" * 201]}, "identifiers"),
        ({"ranked": [{"id": ""}]}, "ranked entry 1: id"),
        ({"ranked": [{"id": "a", "exists": "no"}]}, "ranked entry 1: exists"),
        ({"ranked": [{"id": "a"}, {"id": "a"}]}, "ranked names a baseline id twice"),
        ({"ranked": "a"}, "ranked"),
        ({"waived": "a"}, "waived"),
    ],
)
def test_a_refusal_names_the_line_and_never_the_query_text(
    tmp_path: Path, fields: dict[str, Any], names: str
) -> None:
    said = refusal(write(tmp_path, line(query_id="q0"), line(**fields)))
    assert said.startswith("recording.jsonl:2: ")
    assert names in said
    assert SENTINEL not in said


def test_a_kind_or_class_that_is_not_a_code_is_not_echoed(tmp_path: Path) -> None:
    assert f"'{SENTINEL}'" not in refusal(write(tmp_path, line(kind=SENTINEL)))
    assert f"'{SENTINEL}'" not in refusal(write(tmp_path, line(**{"class": SENTINEL})))


def test_a_repeated_query_id_names_both_lines(tmp_path: Path) -> None:
    said = refusal(write(tmp_path, line(), line()))
    assert said == "recording.jsonl:2: query_id 'q1' is also on line 1"


@pytest.mark.parametrize(
    ("raw", "names"),
    [("{not json", "not JSON"), ("[1, 2]", "not a JSON object"), (b"\xff\xfe{}", "not UTF-8")],
)
def test_a_line_that_is_not_a_json_object_is_refused(
    tmp_path: Path, raw: str | bytes, names: str
) -> None:
    path = tmp_path / "recording.jsonl"
    path.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    assert refusal(path) == f"recording.jsonl:1: the line is {names}"


def test_the_limits_on_queries_and_line_bytes_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recording, "RECORDING_MAX_QUERIES", 3)
    path = write(tmp_path, *(line(query_id=f"q{i}") for i in range(4)))
    assert refusal(path) == "recording.jsonl:4: a recording holds at most 3"
    monkeypatch.setattr(recording, "LINE_MAX_BYTES", 64)
    assert "over 64 bytes" in refusal(write(tmp_path, line()))


def test_a_file_that_cannot_be_read_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(RecordingError, match=r"^absent\.jsonl: cannot be read"):
        read_recording(tmp_path / "absent.jsonl")
    with pytest.raises(RecordingError, match=r"^absent\.csv: cannot be read"):
        read_id_map(tmp_path / "absent.csv")


def write_map(tmp_path: Path, *rows: str, header: str = HEADER) -> Path:
    path = tmp_path / "idmap.csv"
    path.write_text(header + "".join(f"{r}\n" for r in rows))
    return path


def test_the_map_reads_each_row_and_an_empty_state_is_mapped(tmp_path: Path) -> None:
    path = write_map(
        tmp_path,
        "a,doc:a,,,",
        "",
        "b,,,excluded,policy_7",
        'c,"doc:c, two",chat-old,mapped,',
    )
    entries = read_id_map(path).entries
    assert entries["a"] == recording.MapEntry("doc:a", "", "mapped", "")
    assert entries["b"] == recording.MapEntry("", "", "excluded", "policy_7")
    assert entries["c"].address == "doc:c, two" and entries["c"].namespace == "chat-old"


def test_a_map_saved_with_a_byte_order_mark_reads(tmp_path: Path) -> None:
    path = write_map(tmp_path, "a,doc:a,,,", header="\ufeff" + HEADER)
    assert read_id_map(path).entries["a"].address == "doc:a"


def test_the_map_hash_is_of_every_byte_parsed_in_one_read(tmp_path: Path) -> None:
    rows = [f"id-{i},doc:{i},,," for i in range(5000)]  # past the reader's buffer
    path = write_map(tmp_path, *rows, header="\ufeff" + HEADER)
    id_map = read_id_map(path)
    assert len(id_map.entries) == 5000
    assert id_map.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("rows", "header", "names"),
    [
        (["a,doc:a,,,"], "id,address\n", "idmap.csv:1: the header must be"),
        (["a,doc:a,,,", "a,doc:b,,,"], HEADER, "idmap.csv:3: baseline_id is on an earlier row"),
        (["a,doc:a,,gone,"], HEADER, "idmap.csv:2: state 'gone' is not one of"),
        (["a,,,mapped,"], HEADER, "idmap.csv:2: a mapped row needs an address"),
        (["a,,,,"], HEADER, "idmap.csv:2: a mapped row needs an address"),
        (["a,doc:a,,"], HEADER, "idmap.csv:2: the row has 4 fields"),
        (["a,doc:a,,,has space"], HEADER, "idmap.csv:2: reason must be a code"),
    ],
)
def test_a_map_refusal_names_the_row(
    tmp_path: Path, rows: list[str], header: str, names: str
) -> None:
    with pytest.raises(RecordingError) as e:
        read_id_map(write_map(tmp_path, *rows, header=header))
    assert str(e.value).startswith(names)


def test_the_map_row_limit_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recording, "MAP_MAX_ROWS", 2)
    with pytest.raises(RecordingError, match="idmap.csv:4: a map holds at most 2 rows"):
        read_id_map(write_map(tmp_path, "a,doc:a,,,", "b,doc:b,,,", "c,doc:c,,,"))
