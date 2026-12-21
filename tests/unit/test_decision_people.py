"""A decision's people fields: how a read serves them from a stored record, the record keys
they are stored as, and the people tags of the decision's memory row."""

from __future__ import annotations

import json
from datetime import date

import pytest

from server.memory.domain import decision_people as dp
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_schema import SCHEMA_FIELDS

WRITER = "planner"


def test_each_people_field_and_its_basis_is_a_record_key() -> None:
    names = {f["name"] for f in SCHEMA_FIELDS}
    assert {n for f in dp.PEOPLE_FIELDS for n in (f, f"{f}_basis")} <= names


def test_the_extractor_as_decision_maker_reads_as_no_one() -> None:
    record = {"decision_maker": dp.MINING_PROCESS, "decision_maker_basis": "stated"}
    people = dp.read_people(record, writer_agent=dp.MINING_PROCESS)
    assert (people.decision_maker, people.decision_maker_basis) == (None, None)


def test_the_writing_agent_with_no_stored_basis_reads_self() -> None:
    people = dp.read_people({"decision_maker": WRITER}, writer_agent=WRITER)
    assert people.decision_maker == PersonRef(WRITER)
    assert people.decision_maker_basis == "self"
    # Another writer's name with no basis stays without one.
    other = dp.read_people({"decision_maker": "Ana"}, writer_agent=WRITER)
    assert (other.decision_maker, other.decision_maker_basis) == (PersonRef("Ana"), None)


def test_a_stored_basis_is_served_as_stored() -> None:
    record = {
        "decision_maker": WRITER,
        "decision_maker_basis": "reviewed",
        "owner": "Ana",
        "owner_basis": "asserted",
        "due": "2031-04-02",
        "due_basis": "stated",
        "due_text": "early April",
    }
    people = dp.read_people(record, writer_agent=WRITER)
    assert people == People(
        decision_maker=PersonRef(WRITER),
        decision_maker_basis="reviewed",
        owner=PersonRef("Ana"),
        owner_basis="asserted",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="early April",
    )


@pytest.mark.parametrize("basis", ["", "guessed", "Stated", None, 3])
def test_a_basis_outside_the_set_reads_as_none(basis: object) -> None:
    people = dp.read_people({"owner": "Ana", "owner_basis": basis}, writer_agent=WRITER)
    assert people.owner_basis is None


@pytest.mark.parametrize(
    "ref",
    ["{not json", "[]", '"Ana"', '{"keys": ["k1"]}', '{"name": "  "}', "null", ""],
)
def test_an_unreadable_ref_reads_as_the_name_with_no_keys(ref: str) -> None:
    people = dp.read_people({"owner": "Ana", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Ana")


def test_a_ref_is_read_from_its_json_string() -> None:
    ref = json.dumps({"name": "Platform team", "keys": ["k1", "", 7], "group": "group:platform"})
    people = dp.read_people({"owner": "Platform team", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Platform team", ("k1",), "group:platform")


def test_an_unreadable_due_date_reads_as_none_with_its_basis_and_words() -> None:
    record = {"due": "next week", "due_basis": "stated", "due_text": "next week"}
    people = dp.read_people(record, writer_agent=WRITER)
    assert (people.due, people.due_basis, people.due_text) == (None, None, "")


def test_to_record_round_trips_through_json_strings() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        decision_maker_basis="reviewed",
        owner=PersonRef("Platform team", (), "group:platform"),
        owner_basis="field",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="by April 2",
    )
    record = dp.to_record(people)
    assert record["owner_ref"] == '{"group":"group:platform","keys":[],"name":"Platform team"}'
    assert all(isinstance(v, str) for v in record.values())
    stored = json.loads(json.dumps(record))
    assert dp.read_people(stored, writer_agent=WRITER) == people


def test_to_record_writes_none_for_every_unset_field() -> None:
    record = dp.to_record(People())
    assert set(record) == {
        "decision_maker",
        "decision_maker_ref",
        "decision_maker_basis",
        "owner",
        "owner_ref",
        "owner_basis",
        "due",
        "due_basis",
        "due_text",
    }
    assert set(record.values()) == {None}


def test_people_tags_name_each_key_once_owner_first() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        owner=PersonRef("Ana", ("k2", "k1", "k2")),
    )
    assert dp.people_tags(people) == [
        "decision:owner:k2",
        "decision:owner:k1",
        "decision:maker:k1",
        "decision:maker:k2",
    ]
    assert dp.people_tags(People(owner=PersonRef("Ana"))) == []
