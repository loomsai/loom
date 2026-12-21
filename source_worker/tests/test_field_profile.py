"""A field profile: what its paths admit, what `apply` keeps and redacts, and how a
record it read is rendered and revised."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
from loom_source_worker._syntax import MAX_METADATA_BYTES
from loom_source_worker.field_profile import (
    ELEMENT,
    MAX_DEPTH,
    MAX_EMAIL_CHARS,
    MAX_ENTRIES,
    MAX_RENDER_DEPTH,
    MAX_SEGMENT_CHARS,
    FieldCounts,
    FieldProfile,
    FieldsSpec,
    NonFinite,
    TooLarge,
    Unappliable,
    parse_path,
    render,
    revision,
)
from pydantic import ValidationError

_RECORD = {
    "id": "r-1",
    "status": "open",
    "contact": {"email": "pat@example.com", "phone": "+1 555 0100"},
    "notes": "call back",
}


def _profile(keep: list[str], redact: dict[str, str] | None = None) -> FieldProfile:
    return _spec({"keep": keep, "redact": redact or {}}).profile


def _spec(raw: dict[str, Any]) -> FieldsSpec:
    # As a mapping file is read: a JSON array is a tuple in strict mode.
    return FieldsSpec.model_validate_json(json.dumps(raw))


def _applied(profile: FieldProfile, record: Any) -> tuple[dict[str, Any], FieldCounts]:
    counts = FieldCounts()
    return profile.apply(record, counts), counts


def test_a_path_names_keys_and_steps_into_array_elements() -> None:
    assert parse_path("id", "keep[0]") == ("id",)
    assert parse_path("a.b[].c", "keep[0]") == ("a", "b", ELEMENT, "c")
    assert parse_path("rows[]", "keep[0]") == ("rows", ELEMENT)
    assert parse_path(".".join(["k"] * MAX_DEPTH), "keep[0]") == ("k",) * MAX_DEPTH
    assert parse_path("x" * MAX_SEGMENT_CHARS, "keep[0]") == ("x" * MAX_SEGMENT_CHARS,)


@pytest.mark.parametrize(
    "text",
    [
        ".".join(["k"] * (MAX_DEPTH + 1)),
        "x" * (MAX_SEGMENT_CHARS + 1),
        "",
        "a..b",
        "a.",
        "a b",
        "a[]b",
        "a[0]",
        "[]",
        "a[][]",
        "a.b]",
        "a\tb",
    ],
)
def test_a_path_that_breaks_a_rule_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match=re.escape("fields: redact[3] ")):
        parse_path(text, "redact[3]")


@pytest.mark.parametrize(
    ("raw", "refusal"),
    [
        ({"keep": ["id", "pasted-token..x"]}, "keep[1] has a key that is empty"),
        ({"keep": ["id", ".".join(["pasted-token"] * (MAX_DEPTH + 1))]}, "keep[1] is deeper"),
        ({"keep": ["pasted-token", "id", "pasted-token"]}, "keep[2] repeats"),
        (
            {"keep": ["id"], "redact": {"id": "mask", "pasted-token": "mask"}},
            "redact[1] is outside",
        ),
        (
            {"keep": ["id"], "redact": {"id": "mask", "pasted-token": "hash"}},
            "redact[1] names no form",
        ),
        ({"keep": ["id"], "redact": {"pasted-token": 7}}, "redact[0] names no form"),
        ({"keep": ["id"], "redact": {"pasted-token": None}}, "redact[0] names no form"),
        ({"keep": ["id"], "redact": {"pasted-token" * 100: "mask"}}, "redact[0] has a key"),
    ],
)
def test_a_refusal_names_the_entry_and_never_its_path(raw: dict[str, Any], refusal: str) -> None:
    """Fails when a refusal echoes a path's text, which a host's log, `spec-check` and
    the qualify run print: a spec is operator input and may hold a token pasted by
    mistake. A form pydantic checked itself would put the path in the error's location."""
    with pytest.raises(ValidationError) as refused:
        _spec(raw)
    assert f"fields: {refusal}" in str(refused.value)
    assert "pasted-token" not in str(refused.value)


def test_a_spec_is_bounded_and_holds_together() -> None:
    many = [f"k{n}" for n in range(MAX_ENTRIES + 1)]
    for raw in (
        {"keep": many},
        {"keep": ["a"], "redact": {f"a.k{n}": "mask" for n in range(MAX_ENTRIES + 1)}},
        {"keep": []},
        {"keep": ["a"], "redact": {"b": "mask"}},
        {"keep": ["a.b"], "redact": {"a": "mask"}},
        {"keep": ["a", "a"]},
        {"keep": ["a"], "redact": {"a": "hash"}},
        {"keep": ["a"], "other": 1},
        {"keep": ["a b"]},
    ):
        with pytest.raises(ValidationError):
            _spec(raw)
    _spec({"keep": many[:MAX_ENTRIES]})


def test_a_redaction_under_a_value_kept_whole_is_admitted() -> None:
    profile = _profile(["contact"], {"contact.email": "domain"})
    assert profile.keeps(("contact", "email"))
    assert not profile.keeps(("id",))
    # A redaction at, above or inside the value.
    assert profile.redacts_within(("contact",))
    assert profile.redacts_within(("contact", "email"))
    assert profile.redacts_within(("contact", "email", "x"))
    assert not profile.redacts_within(("contact", "phone"))
    assert not profile.redacts_within(("id",))


@pytest.mark.parametrize(
    ("redact", "refusal"),
    [
        ({"contact": "mask", "contact.email": "domain"}, "redact[1] is inside redact[0]"),
        ({"contact.email": "domain", "contact": "mask"}, "redact[0] is inside redact[1]"),
        ({"items[]": "drop", "items[].sku": "mask"}, "redact[1] is inside redact[0]"),
    ],
    ids=["parent-first", "child-first", "element"],
)
def test_a_redaction_inside_another_is_refused_in_either_order(
    redact: dict[str, str], refusal: str
) -> None:
    """Fails when a redaction inside another's path loads: the two would apply or refuse
    by the order they are written in, which the digest and the summary do not show."""
    with pytest.raises(ValidationError, match=re.escape(refusal)):
        _spec({"keep": ["contact", "items"], "redact": redact})
    # Two siblings, and a path that merely starts with another's text, load.
    _profile(["contact"], {"contact.email": "domain", "contact.phone": "mask"})
    _profile(["contact", "contacts"], {"contact": "mask", "contacts.email": "domain"})


def test_the_digest_does_not_depend_on_the_order_keep_is_written_in() -> None:
    one = _profile(["id", "status"], {"status": "mask"})
    other = _profile(["status", "id"], {"status": "mask"})
    assert one.digest == other.digest
    assert one.keep == ("id", "status")
    assert _profile(["id", "status"]).digest != one.digest
    assert _profile(["id", "status"], {"status": "drop"}).digest != one.digest


def test_only_kept_fields_leave_and_an_email_keeps_its_domain() -> None:
    profile = _profile(["id", "status", "contact.email"], {"contact.email": "domain"})
    before = copy.deepcopy(_RECORD)
    kept, counts = _applied(profile, _RECORD)
    assert kept == {"id": "r-1", "status": "open", "contact": {"email": "example.com"}}
    assert counts.fields_dropped == 2
    assert counts.redactions == {"domain": 1}
    assert _RECORD == before


def test_a_profile_keeps_a_field_of_each_array_element() -> None:
    profile = _profile(["items[].sku"])
    record = {"items": [{"sku": "a-1", "price": 3}, {"sku": "b-2"}, "loose", {"price": 4}]}
    kept, counts = _applied(profile, record)
    assert kept == {"items": [{"sku": "a-1"}, {"sku": "b-2"}, {}]}
    # The price twice, and the element that is not an object.
    assert counts.fields_dropped == 3


def test_a_missing_kept_field_is_skipped() -> None:
    kept, counts = _applied(_profile(["id", "owner.name"], {"owner.name": "mask"}), {"id": "x"})
    assert kept == {"id": "x"}
    assert counts == FieldCounts()


def test_a_value_of_another_type_than_a_keep_path_needs_is_dropped() -> None:
    kept, counts = _applied(_profile(["id", "contact.email"]), {"id": "x", "contact": "none"})
    assert kept == {"id": "x"}
    assert counts.fields_dropped == 1


@pytest.mark.parametrize(
    ("value", "form", "out"),
    [
        ("Pat@Example.COM", "domain", "example.com"),
        ("not an address", "domain", "masked"),
        ("pat@localhost", "domain", "masked"),
        (42, "domain", "masked"),
        ({"a": 1}, "mask", "masked"),
        ("pat@example.com", "mask", "masked"),
    ],
)
def test_each_form_replaces_the_value(value: Any, form: str, out: str) -> None:
    kept, counts = _applied(_profile(["id", "v"], {"v": form}), {"id": "x", "v": value})
    assert kept == {"id": "x", "v": out}
    assert counts.redactions == {form: 1}


def test_domain_masks_a_value_longer_than_an_address() -> None:
    """Fails when `domain` reads a value of any length with the email pattern, which
    backtracks for a time quadratic in the length of a value with many dots after its
    `@`: an upstream record would stall the worker."""
    longest = "p" * (MAX_EMAIL_CHARS - len("@example.com")) + "@example.com"
    profile = _profile(["v"], {"v": "domain"})
    assert _applied(profile, {"v": longest})[0] == {"v": "example.com"}
    assert _applied(profile, {"v": "p" + longest})[0] == {"v": "masked"}


def test_drop_removes_the_value_and_a_null_is_left_alone() -> None:
    profile = _profile(["id", "v", "rows[].secret"], {"v": "drop", "rows[].secret": "drop"})
    kept, counts = _applied(profile, {"id": "x", "v": "y", "rows": [{"secret": 1}, {}]})
    assert kept == {"id": "x", "rows": [{}, {}]}
    assert counts.redactions == {"drop": 2}
    kept, counts = _applied(profile, {"id": "x", "v": None})
    assert kept == {"id": "x", "v": None}
    assert counts.redactions == {}


def test_many_redactions_under_a_wildcard_apply_in_one_walk() -> None:
    """Fails when the redactions of a long array do not each apply to every element as
    they would alone, or change the input: 40 redactions under `rows[]`, kept whole,
    over 2,000 elements, two under `items[]`, built by the keep walk, and one beside."""
    names = [f"f{n}" for n in range(50)]
    forms = ("domain", "mask", "drop")
    redact = {f"rows[].{name}": forms[n % 3] for n, name in enumerate(names[:40])}
    redact |= {"items[].a": "mask", "items[].b": "drop", "owner": "domain"}
    profile = _profile(["rows[]", "items[].a", "items[].b", "owner"], redact)
    rows = [{name: f"u{i}@Example.com" for name in names} | {"n": i} for i in range(2000)]
    items = [{"a": i, "b": i, "c": i} for i in range(2000)]
    record = {"rows": rows, "items": items, "owner": "Pat@Example.com", "notes": "x"}
    before = copy.deepcopy(record)
    kept, counts = _applied(profile, record)

    def row(i: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for n, name in enumerate(names):
            form = forms[n % 3] if n < 40 else None
            if form != "drop":
                out[name] = {"domain": "example.com", "mask": "masked"}.get(
                    form or "", f"u{i}@Example.com"
                )
        return out | {"n": i}

    assert kept == {
        "rows": [row(i) for i in range(2000)],
        "items": [{"a": "masked"} for _ in range(2000)],
        "owner": "example.com",
    }
    # Each row's 14 domains, 13 masks and 13 drops, each item's mask and drop, the owner.
    assert counts.redactions == {"domain": 14 * 2000 + 1, "mask": 14 * 2000, "drop": 14 * 2000}
    # Each item's `c`, and the notes.
    assert counts.fields_dropped == 2000 + 1
    assert record == before
    assert kept["rows"][0] is not rows[0]


def test_a_redaction_inside_a_value_kept_whole_reaches_every_element() -> None:
    profile = _profile(["people"], {"people[].email": "domain"})
    record = {"people": [{"email": "a@example.com", "name": "A"}, {"name": "B"}]}
    kept, counts = _applied(profile, record)
    assert kept == {"people": [{"email": "example.com", "name": "A"}, {"name": "B"}]}
    assert counts.redactions == {"domain": 1}
    assert record["people"][0]["email"] == "a@example.com"


@pytest.mark.parametrize(
    "record",
    [
        {"id": "x", "contact": "pat@example.com"},
        {"id": "x", "contact": ["pat@example.com"]},
        {"id": "x", "people": {"email": "pat@example.com"}},
    ],
)
def test_a_value_kept_whole_of_another_type_than_a_redaction_needs_is_refused(
    record: dict[str, Any],
) -> None:
    profile = _profile(
        ["id", "contact", "people"], {"contact.email": "mask", "people[].email": "mask"}
    )
    before = copy.deepcopy(record)
    counts = FieldCounts(fields_dropped=1)
    with pytest.raises(Unappliable):
        profile.apply(record, counts)
    assert record == before
    assert counts == FieldCounts(fields_dropped=1)


@pytest.mark.parametrize("record", [["a"], "text", None, 3])
def test_a_record_that_is_not_an_object_is_refused(record: Any) -> None:
    with pytest.raises(Unappliable):
        _profile(["id"]).apply(record, FieldCounts())


def test_the_columns_are_the_top_level_keys_each_once() -> None:
    assert _profile(["b.x", "a", "b.y"]).columns() == ("a", "b")


def test_the_summary_lists_keep_and_each_redaction() -> None:
    profile = _profile(["status", "contact.email"], {"contact.email": "domain", "status": "mask"})
    assert profile.summary() == {
        "keep": ["contact.email", "status"],
        "redact": ["contact.email: domain", "status: mask"],
    }


def test_a_record_renders_as_one_line_per_leaf() -> None:
    record = {
        "id": "r-1",
        "contact": {"email": "example.com", "age": 4},
        "items": [{"sku": "a"}, {"sku": "b"}],
        "tags": [],
        "flag": None,
        "name": "Zoë",
    }
    text = "\n".join(
        [
            "id: r-1",
            "contact.email: example.com",
            "contact.age: 4",
            "items[].sku: a",
            "items[].sku: b",
            "tags: []",
            "flag: null",
            "name: Zoë",
        ]
    )
    assert render(record, 4_000_000) == text
    # The bound is in UTF-8 bytes: the text fits exactly, and one byte less refuses it.
    assert render(record, len(text.encode())) == text
    with pytest.raises(TooLarge):
        render(record, len(text.encode()) - 1)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_number_is_refused_where_it_would_be_written(number: float) -> None:
    """Fails when NaN or an infinity, which a JSON parser reads and JSON holds no number
    for, raises ValueError from the canonical JSON of its line, which no reader turns
    into a refusal of the one document."""
    with pytest.raises(NonFinite):
        render({"id": "r-1", "items": [{"score": number}]}, 4_000_000)


def _nested(depth: int) -> dict[str, Any]:
    """A record of `depth` objects, each but the last holding the next."""
    record: dict[str, Any] = {"a": "x"}
    for _ in range(depth - 1):
        record = {"a": record}
    return record


def test_a_record_nested_past_the_bound_is_refused() -> None:
    """Fails when a kept value nested deeper than the interpreter recurses raises
    RecursionError, which would end the worker on every turn that reads the record,
    instead of the refusal its reader counts against the one document."""
    assert render(_nested(MAX_RENDER_DEPTH), 4_000_000) == ".".join("a" * MAX_RENDER_DEPTH) + ": x"
    for depth in (MAX_RENDER_DEPTH + 1, 1_200):
        with pytest.raises(TooLarge):
            render(_nested(depth), 4_000_000)


class _Counted(list[Any]):
    """An array that counts the elements read from it."""

    read = 0

    def __iter__(self) -> Iterator[Any]:
        for item in super().__iter__():
            self.read += 1
            yield item


def test_a_rendering_past_the_bound_is_refused_before_the_rest_is_built() -> None:
    """Fails when the rendering is built whole before its size is checked: a value of
    many leaves, or one under a long path, would hold leaves times path bytes."""
    items = _Counted(["v" * 90] * 100_000)
    with pytest.raises(TooLarge):
        render({"items": items}, 1_000)
    # A line and its line feed are 100 bytes: the eleventh passes the bound, and no
    # element after it is read.
    assert items.read == 11
    under = _Counted([1])
    with pytest.raises(TooLarge):
        render({"k" * 2_000: {"a": under}}, 1_000)
    assert under.read == 0


def test_a_revision_names_the_profile_it_was_read_through() -> None:
    digest = hashlib.sha256(b"profile").hexdigest()
    assert revision("v7", digest) == f"v7~f{digest[:16]}"
    assert revision("v7", "") == "v7"
    assert revision("", digest) == ""
    long = "r" * MAX_METADATA_BYTES
    folded = revision(long, digest)
    assert folded == hashlib.sha256(long.encode()).hexdigest() + f"~f{digest[:16]}"
    assert len(revision("r" * (MAX_METADATA_BYTES - 18), digest)) == MAX_METADATA_BYTES
