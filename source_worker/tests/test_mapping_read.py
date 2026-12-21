"""How the mapped reader reads a result: dates, the revision that carries a link, the
paths of both versions, and what of a mapping this build runs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.mapping import load
from loom_source_worker.mapping_read import (
    at,
    date_of,
    effective_revision,
    every,
    fields_profile,
    found,
    strings,
    unsupported,
)
from loom_source_worker.sync_types import ReaderError
from test_mapping_v2 import _LIVE_OP, v2

_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example" / "mapping.json"


def _refused(call: Any, *args: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        call(*args)
    return refused.value.code


def test_an_iso_date_is_kept_as_sent_when_it_has_an_offset() -> None:
    assert date_of("2026-03-01T10:00:00.000Z", "iso8601") == "2026-03-01T10:00:00.000Z"
    assert date_of("2026-03-01T12:00:00+02:00", "iso8601") == "2026-03-01T12:00:00+02:00"
    for odd in ("2026-03-01T10:00:00", "yesterday", 1700000000):
        assert _refused(date_of, odd, "iso8601") == "protocol"


@pytest.mark.parametrize("fmt", ["iso8601", "epoch_s", "epoch_ms"])
def test_no_date_and_the_epoch_give_an_empty_date(fmt: str) -> None:
    """Fails when an absent date, or the epoch an upstream writes for none, becomes a
    date: an absent date stays empty."""
    for empty in (None, "", 0):
        assert date_of(empty, fmt) == ""  # type: ignore[arg-type]
    assert date_of("1970-01-01T00:00:00Z", "iso8601") == ""
    assert date_of("1970-01-01T01:00:00+01:00", "iso8601") == ""
    assert date_of("0", "epoch_s") == ""


def test_an_epoch_number_reads_as_a_utc_date() -> None:
    assert date_of(1700000000000, "epoch_ms") == "2023-11-14T22:13:20Z"
    assert date_of("1700000000", "epoch_s") == "2023-11-14T22:13:20Z"
    assert date_of(1700000000123, "epoch_ms") == "2023-11-14T22:13:20.123Z"
    for odd in (-1, 1.5, True, "17e8", "2023-11-14T22:13:20Z", 10**20):
        assert _refused(date_of, odd, "epoch_s") == "protocol", odd


def test_a_moved_link_is_another_revision() -> None:
    """Fails when the link is not folded into the revision, two links give one revision,
    or a long revision passes the bound on a revision once the link is added."""
    a, b = "https://docs.example.test/a", "https://docs.example.test/b"
    assert effective_revision("r", "") == "r"
    assert effective_revision("", a) == ""
    moved = effective_revision("r", a)
    assert moved == "r~" + hashlib.sha256(a.encode()).hexdigest()[:16]
    assert effective_revision("r", b) != moved
    assert effective_revision("r", a) == moved
    long = "r" * 2040
    hashed = effective_revision(long, a)
    assert hashed == hashlib.sha256(long.encode()).hexdigest() + moved[1:]
    assert effective_revision("r" * 2031, a) == "r" * 2031 + moved[1:]


def test_a_json_path_reads_what_a_key_list_reads() -> None:
    value = {"page": {"title": "Runbook", "owner": None, "labels": ["a", "b"]}}
    assert at(value, "$.page.title") == at(value, ("page", "title")) == "Runbook"
    assert found(value, "$.page.owner") is None and found(value, "$.page.none") is None
    assert found(value, "$.absent.deeper") is None
    assert _refused(found, value, "$.page.title.deeper") == "protocol"
    assert _refused(at, value, "$.page.owner") == "protocol"
    # One value is read where a path reaches many.
    assert _refused(found, value, "$.page.labels[*]") == "protocol"


def test_tags_and_access_lists_read_through_a_star() -> None:
    value = {"labels": [{"name": "ops"}, {"name": "db"}], "share": {"people": ["ana@example.com"]}}
    assert every(value, "$.labels[*].name") == ("ops", "db")
    assert every(value, "$.labels") == ()  # objects are no tags
    assert every({"labels": None}, "$.labels[*].name") == ()
    assert every({"labels": "ops"}, "$.labels[*].name") == ()
    assert strings(value, "$.share.people") == ("ana@example.com",)
    assert strings(value, "$.share.people[*]") == ("ana@example.com",)
    for odd in ({}, {"share": {"people": None}}, {"share": {"people": [1]}}):
        assert _refused(strings, odd, "$.share.people") == "protocol"


def test_this_build_runs_every_feature_of_the_example() -> None:
    """Fails when a version 1 mapping, or a version 2 one with only the keys this build
    runs, is named unsupported, or when a feature this build does not run is not."""
    assert unsupported(load(_EXAMPLE.read_bytes())) == ()
    assert unsupported(load(json.dumps(v2()).encode())) == ()
    follow_up = {
        "name": "comments",
        "call": {
            "tool": "fetch-page",
            "definition_sha256": "0" * 64,
            "arguments": {"id": {"$value": "document_id"}},
        },
    }
    raw = v2()
    raw["fetch"]["follow_ups"] = [follow_up]
    raw["error_states"] = [
        {"matcher": {"is_error": True, "text_prefix": "Locked:"}, "state": "rate_limited"}
    ]
    raw["pacing"] = {"requests_per_second": 2}
    assert unsupported(load(json.dumps(raw).encode())) == ("follow_ups", "error_states", "pacing")
    # A live operation runs through a tool, and a live HTTP call does not run.
    live = v2()
    live["live_ops"] = [_LIVE_OP]
    assert unsupported(load(json.dumps(live).encode())) == ()
    live["live_ops"] = [{**_LIVE_OP, "call": {"path": ["search"], "query": {"q": {"$param": "q"}}}}]
    assert unsupported(load(json.dumps(live).encode())) == ("http",)


def test_the_fields_profile_names_what_the_mapping_fills() -> None:
    assert fields_profile(load(_EXAMPLE.read_bytes())) == {"title", "link", "modified_at"}
    raw = v2()
    raw["list"]["created_path"] = "$.created"
    raw["list"]["author_path"] = "$.owner.name"
    assert fields_profile(load(json.dumps(raw).encode())) == {
        "title",
        "link",
        "modified_at",
        "created_at",
        "author",
    }
