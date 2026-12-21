"""A mirrored document's permission list from Drive permissions, and its stored form
(server/knowledge/domain/access_list.py)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import access_list

CHECKED = "2030-05-01T12:00:00+00:00"
LATER = "2030-05-01T13:00:00+00:00"


def _perm(kind: str, **kw: Any) -> dict[str, Any]:
    return {"type": kind, "role": kw.pop("role", "reader"), **kw}


def test_every_drive_role_and_discoverable_share_is_listed() -> None:
    got = access_list.from_drive_permissions(
        [
            _perm("user", role="owner", emailAddress="Owner@Example.com"),
            _perm("user", role="commenter", emailAddress="b@example.com"),
            # Offered ownership, and a writer meanwhile.
            _perm("user", role="writer", emailAddress="c@example.com", pendingOwner=True),
            _perm("group", role="writer", emailAddress="Team@Example.com"),
            _perm("user", role="organizer", emailAddress="d@example.com"),
            _perm("user", role="fileOrganizer", emailAddress="e@example.com"),
            _perm("domain", domain="Example.com", allowFileDiscovery=True),
            _perm("anyone", allowFileDiscovery=True),
        ]
    )
    assert got == access_list.AccessList(
        emails=(
            "b@example.com",
            "c@example.com",
            "d@example.com",
            "e@example.com",
            "owner@example.com",
        ),
        groups=("team@example.com",),
        domains=("example.com",),
        anyone=True,
    )


@pytest.mark.parametrize(
    "permission",
    [
        _perm("domain", domain="example.com", allowFileDiscovery=False),  # link-only
        _perm("domain", domain="example.com"),  # discoverability unknown
        _perm("anyone", allowFileDiscovery=False),
        _perm("anyone"),  # discoverability unknown
        _perm("user", emailAddress="gone@example.com", deleted=True),
        _perm("user", role="unknownRole", emailAddress="x@example.com"),
        _perm("audience", emailAddress="x@example.com"),
        _perm("user", emailAddress="  "),
        _perm("user", emailAddress=123),
        _perm("user", role="published_reader", emailAddress="x@example.com", view="published"),
        _perm("user", role="reader", emailAddress="x@example.com", view="published"),
        _perm("anyone", role="reader", allowFileDiscovery=True, view="published"),
    ],
)
def test_a_permission_that_cannot_be_trusted_admits_nobody(permission: dict[str, Any]) -> None:
    assert access_list.from_drive_permissions([permission]) == access_list.AccessList()


def test_an_absent_permissions_field_reads_unread_and_an_empty_one_admits_nobody() -> None:
    assert access_list.from_drive_permissions(None) == access_list.UNREAD
    assert access_list.from_drive_permissions([]) == access_list.AccessList()  # read, and empty


def test_unread_is_stored_empty_as_every_other_writer_stores_it() -> None:
    assert access_list.to_json(access_list.UNREAD) == ""


def test_a_read_list_that_admits_nobody_is_stored_apart_from_unread() -> None:
    nobody = access_list.AccessList()
    assert access_list.to_json(nobody) != ""
    assert access_list.from_json(access_list.to_json(nobody)) == nobody
    assert nobody != access_list.UNREAD


def test_the_stored_form_round_trips_and_compares_equal_for_one_list() -> None:
    a = access_list.AccessList(
        emails=("a@example.com",),
        owner="user:a",
        groups=("team@example.com",),
        domains=("example.com",),
        anyone=True,
    )
    text = access_list.to_json(a)
    assert access_list.from_json(text) == a
    respelled = access_list.from_drive_permissions(
        [
            _perm("user", emailAddress="b@example.com"),
            _perm("user", emailAddress="A@example.com"),
            _perm("user", emailAddress="a@example.com"),
        ]
    )
    assert access_list.to_json(respelled) == access_list.to_json(
        access_list.AccessList(emails=("a@example.com", "b@example.com"))
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '{"emails": ["a@example.com"]}',  # no `unread: false`
        '{"unread": true, "emails": ["a@example.com"]}',
        '{"unread": "false", "anyone": true}',
        '{"unread": false, "anyone": true, "emails": "a@example.com"}',
        '{"unread": false, "anyone": "yes"}',
        '{"unread": false, "owner": 7}',
        '{"unread": false, "emails": ["a@example.com", 5]}',
        '{"unread": false, "anyone": true, "except": ["a@example.com"]}',
    ],
)
def test_anything_but_a_read_list_is_unread(text: str) -> None:
    assert access_list.from_json(text) == access_list.UNREAD


def test_a_list_built_directly_is_kept_in_the_one_spelling() -> None:
    built = access_list.AccessList(emails=("B@example.com", "a@example.com", "a@example.com"))
    assert built == access_list.AccessList(emails=("a@example.com", "b@example.com"))


def test_an_unread_list_that_names_someone_is_refused() -> None:
    with pytest.raises(ValueError, match="unread"):
        access_list.AccessList(unread=True, emails=("a@example.com",))


def test_only_a_worker_upload_takes_a_permission_list_and_no_operation_answers_one() -> None:
    """Fails when an op answers a stored list, takes the stored form, or takes the wire
    list anywhere but a worker's upload and the bulk write that refuses it."""
    from server.operations.registry import ALL_OPERATIONS

    takes = {"knowledge.source.worker.put", "knowledge.bulk_add"}
    for op in ALL_OPERATIONS:
        for model in (op.input_model, op.output_model):
            schema = json.dumps(model.model_json_schema())
            assert "access_json" not in schema, op.name
            if model is op.input_model and op.name in takes:
                assert '"AccessListIn"' in schema, op.name
                schema = schema.replace("AccessListIn", "")
            assert "AccessList" not in schema, op.name


def test_the_common_list_is_never_wider_than_either() -> None:
    a = access_list.AccessList(
        emails=("ann@example.com", "bob@example.com"), domains=("example.com",), anyone=True
    )
    b = access_list.AccessList(emails=("Ann@example.com",), groups=("eng@example.com",))
    both = access_list.common(a, b)
    assert both == access_list.AccessList(emails=("ann@example.com",))
    assert access_list.common(a, access_list.UNREAD) == access_list.UNREAD
    assert access_list.common(access_list.AccessList(owner="u1"), access_list.AccessList()) == (
        access_list.AccessList()
    )


def test_a_list_without_a_check_time_is_stored_as_before() -> None:
    """Fails when a native writer's row changes bytes because the field exists: every
    stored list without `checked_at` keeps the form a build before it wrote."""
    native = access_list.AccessList(emails=("a@example.com",))
    assert "checked_at" not in access_list.to_json(native)
    checked = access_list.AccessList(emails=("a@example.com",), checked_at=CHECKED)
    assert access_list.from_json(access_list.to_json(checked)) == checked


@pytest.mark.parametrize("value", ["2030-05-01T12:00:00", "yesterday", 7])
def test_a_check_time_that_is_no_time_with_an_offset_reads_unread(value: Any) -> None:
    """Fails when a stored list whose time cannot be judged admits anyone."""
    text = json.dumps({"unread": False, "emails": ["a@example.com"], "checked_at": value})
    assert access_list.from_json(text) == access_list.UNREAD


def test_a_check_time_is_refused_on_an_unread_list_and_without_an_offset() -> None:
    """Fails when a list is built with a time that `fresh` could not judge."""
    with pytest.raises(ValueError):
        access_list.AccessList(unread=True, checked_at=CHECKED)
    with pytest.raises(ValueError):
        access_list.AccessList(checked_at="2030-05-01T12:00:00")


def test_the_common_list_keeps_the_older_check_time() -> None:
    """Fails when two lists' common one is trusted from the newer read."""
    older = access_list.AccessList(emails=("a@example.com",), checked_at=CHECKED)
    newer = access_list.AccessList(emails=("a@example.com",), checked_at=LATER)
    assert access_list.common(older, newer).checked_at == CHECKED
    assert access_list.common(older, access_list.AccessList(emails=("a@example.com",))) == (
        access_list.AccessList(emails=("a@example.com",))
    )


def test_a_list_is_fresh_within_its_bound_only() -> None:
    """Fails when an unread list, one with no time, one past the bound or one from a
    future clock counts as fresh."""
    at = datetime.fromisoformat(CHECKED)
    checked = access_list.AccessList(emails=("a@example.com",), checked_at=CHECKED)
    assert access_list.fresh(checked, bound_s=3600, now=at + timedelta(seconds=3599))
    assert not access_list.fresh(checked, bound_s=3600, now=at + timedelta(seconds=3601))
    assert not access_list.fresh(checked, bound_s=3600, now=at - timedelta(minutes=10))
    assert not access_list.fresh(access_list.AccessList(), bound_s=3600, now=at)
    assert not access_list.fresh(access_list.UNREAD, bound_s=3600, now=at)


def test_the_keys_follow_the_stored_expressions_order() -> None:
    """Fails when the keys a list gives differ in order or content from what the store's
    key column holds for it: `e:`, `d:`, then the markers, each once."""
    listed = access_list.AccessList(
        emails=("b@example.com", "ä@example.com"),
        owner="user:a",
        groups=("eng@example.com",),
        domains=("example.com",),
        anyone=True,
        checked_at=CHECKED,
    )
    assert access_list.access_keys(listed) == [
        "e:b@example.com",
        "e:ä@example.com",
        "d:example.com",
        "owner",
        "group",
        "anyone",
        "email_unicode",
    ]
    assert access_list.access_keys(access_list.UNREAD) == []
    assert access_list.entry_count(listed) == 4


@pytest.mark.parametrize("kind", access_list.DISCOVERABILITY)
def test_each_class_round_trips_through_the_stored_form(kind: str) -> None:
    """Fails when a stored class reads back as another, or a list with one as unread."""
    listed = access_list.AccessList(
        emails=("a@example.com",), checked_at=CHECKED, discoverability=kind
    )
    assert access_list.from_json(access_list.to_json(listed)) == listed


@pytest.mark.parametrize("value", ["secret", "ORG", "", 3, None, ["org"]])
def test_a_class_that_is_none_of_the_known_reads_unread(value: Any) -> None:
    """Fails when a stored list whose class this build does not know admits anyone: a
    later class may narrow who finds it. An empty class is the derived one."""
    text = json.dumps({"unread": False, "emails": ["a@example.com"], "discoverability": value})
    read = access_list.from_json(text)
    if value == "":
        assert read == access_list.AccessList(emails=("a@example.com",))
    else:
        assert read == access_list.UNREAD
    with pytest.raises(ValueError):
        access_list.AccessList(discoverability="secret")
    with pytest.raises(ValueError):
        access_list.AccessList(unread=True, discoverability="org")


def test_a_list_without_a_class_is_stored_as_before_and_a_class_keeps_its_keys() -> None:
    """Fails when the key is stored for a list that has none, so a server-pulled list's
    bytes change, or when a class changes the keys the store selects candidates by."""
    listed = access_list.AccessList(domains=("example.com",), anyone=True)
    assert "discoverability" not in access_list.to_json(listed)
    classed = access_list.AccessList(domains=("example.com",), anyone=True, discoverability="org")
    assert json.loads(access_list.to_json(classed))["discoverability"] == "org"
    assert access_list.access_keys(classed) == access_list.access_keys(listed)


def test_the_wire_list_takes_each_class_and_carries_it_to_the_stored_list() -> None:
    """Fails when the wire's classes and the stored ones differ, or a sent class is not
    stored."""
    from typing import get_args

    from server.knowledge.api.models_access import AccessListIn

    field = AccessListIn.model_fields["discoverability"].annotation
    (choices, _none) = get_args(field)
    assert get_args(choices) == access_list.DISCOVERABILITY
    at = datetime.fromisoformat(CHECKED)
    sent = AccessListIn(anyone=True, checked_at=at, discoverability="public")
    assert sent.to_domain(max_entries=10, now=at).discoverability == "public"
    assert AccessListIn(anyone=True, checked_at=at).to_domain(max_entries=10, now=at) == (
        access_list.AccessList(anyone=True, checked_at=CHECKED)
    )
