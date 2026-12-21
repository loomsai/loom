"""A mapping with a field profile: what `load` refuses around it, the document the mapped
reader builds through it, and what the sync engine puts and counts."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections import Counter
from typing import Any

import pytest
from loom_source_worker.field_profile import FieldCounts
from loom_source_worker.mapping import digest, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import ReaderError, SyncDocument, ToolResult
from test_mapped_v2_reader import _deadline, _listed, _raw, _reader, _Upstream
from test_sync_engine import _NO_COUNTS, _Backend, _Server, _turn

_KEEP = {"keep": ["id", "status", "contact.email"], "redact": {"contact.email": "domain"}}
_RENDERED = "id: {id}\nstatus: open\ncontact.email: example.com"
# What the upstream holds that the profile keeps out, or redacts away.
_LEFT_OUT = ("pat@", "555", "call back", "phone", "notes", "Listed title", "Listed author")


def _record(document_id: str) -> dict[str, Any]:
    return {
        "id": document_id,
        "status": "open",
        "contact": {"email": "Pat@Example.com", "phone": "+1 555 0100"},
        "notes": "call back",
    }


def _upstream() -> _Upstream:
    """Two listed records, each with a listed title, author and creation time."""
    upstream = _Upstream()
    for item in upstream.items:
        item.update(name="Listed title", by="Listed author", made="2025-01-01T00:00:00Z")
    upstream.pages = {key: _record(key) for key in ("d1", "d2")}
    return upstream


def _profiled(fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """The reader tests' mapping, read through `fields`: its fetch reads the id alone,
    and the document's text is the profiled record."""
    raw = _raw(title_path="$.name", author_path="$.by", created_path="$.made")
    for key in ("title_path", "text_path", "tags_path", "modified_path"):
        del raw["fetch"][key]
    for key in ("created_path", "author_path"):
        del raw["fetch"][key]
    raw["fields"] = copy.deepcopy(fields or _KEEP)
    return raw


def _load(raw: dict[str, Any]) -> Any:
    return load(json.dumps(raw).encode())


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (lambda raw: raw["fetch"].update(title_path="$.title"), "fetch.title_path reads outside"),
        (lambda raw: raw["fetch"].update(tags_path="$.contact[*].x"), "fetch.tags_path reads"),
        (lambda raw: raw["fields"]["redact"].update(id="mask"), "fetch.id_path is redacted"),
        (lambda raw: raw["fields"].update(keep=["status"], redact={}), "fetch.id_path reads"),
        (lambda raw: raw["fields"].update(keep=[]), "keep"),
        (lambda raw: raw["fields"]["redact"].update(notes="drop"), r"redact\[1\] is outside"),
    ],
)
def test_a_profile_a_fetch_reads_around_is_refused(change: Any, refusal: str) -> None:
    raw = _profiled()
    _load(raw)
    change(raw)
    with pytest.raises(ValueError, match=refusal):
        _load(raw)


def test_a_fetch_reads_only_under_a_kept_path() -> None:
    raw = _profiled({"keep": ["id", "contact", "labels[]"], "redact": {}})
    raw["fetch"].update(author_path="$.contact.name", tags_path="$.labels[*].name")
    _load(raw)


def test_a_redacted_revision_is_refused() -> None:
    """Fails when a fetch whose revision path is redacted loads: each record's revision
    would read `masked`, so the engine would count an edited record unchanged and never
    send it again."""
    raw = _profiled({"keep": ["id", "status", "rev"], "redact": {}})
    raw["fetch"]["revision_path"] = "$.rev"
    _load(raw)
    raw["fields"]["redact"]["rev"] = "mask"
    with pytest.raises(ValueError, match="fetch.revision_path is redacted"):
        _load(raw)


@pytest.mark.parametrize(
    ("key", "path", "redact"),
    [
        ("modified_path", "$.touched", {"touched": "mask"}),
        ("created_path", "$.born", {"born": "drop"}),
        ("access_emails_path", "$.inbox", {"inbox[]": "domain"}),
        ("access_groups_path", "$.teams[*].name", {"teams[].name": "mask"}),
        ("access_domains_path", "$.orgs", {"orgs": "drop"}),
        ("access_anyone_path", "$.open", {"open": "mask"}),
    ],
)
def test_a_redacted_date_or_access_path_is_refused(
    key: str, path: str, redact: dict[str, str]
) -> None:
    """Fails when a fetch loads whose date or access path a redaction changes, at the
    path, above it or inside it: a masked date fails every document as no date, and a
    redacted access list names `masked` or a bare domain as a reader of a mirrored copy.
    Fails too when the refusal names the path rather than the fetch key."""
    top = path.removeprefix("$.").split("[")[0]
    raw = _profiled({"keep": ["id", "status", top], "redact": {}})
    raw["fetch"][key] = path
    _load(raw)
    raw["fields"]["redact"] = redact
    with pytest.raises(ValueError, match=f"fields: fetch.{key} is redacted") as refused:
        _load(raw)
    assert top not in str(refused.value)


def test_a_json_result_without_a_text_path_needs_a_profile() -> None:
    raw = _profiled()
    del raw["fields"]
    with pytest.raises(ValueError, match="without a field profile names its text path"):
        _load(raw)


def test_a_mapping_without_fields_keeps_its_digest() -> None:
    plain = _raw()
    assert digest(_load(plain)) == digest(_load({**plain, "fields": None}))
    profiled = _profiled()
    reordered = _profiled({**_KEEP, "keep": list(reversed(_KEEP["keep"]))})
    assert digest(_load(profiled)) == digest(_load(reordered))
    other = _profiled({**_KEEP, "redact": {"contact.email": "mask"}})
    assert digest(_load(other)) != digest(_load(profiled))


async def test_a_profiled_record_leaves_with_only_its_kept_fields_redacted() -> None:
    reader = _reader(_upstream(), _profiled())
    listed, _ = await _listed(reader)
    document = await reader.fetch("d1", deadline=_deadline())
    profile = _load(_profiled()).fields.profile
    assert document == SyncDocument(
        id="d1",
        # No title, author or creation time is kept: the listing's do not fill them.
        title="d1",
        text=_RENDERED.format(id="d1"),
        link="",
        revision=listed["d1"].revision,
        modified_at="2026-03-02T09:30:00Z",
        mime_type="text/plain",
        fields_digest=profile.digest,
    )
    assert reader.fields_digest == profile.digest
    # The phone and the notes.
    assert reader.field_counts.fields_dropped == 2
    assert reader.field_counts.redactions == {"domain": 1}


async def test_a_kept_text_path_is_read_from_the_profiled_record() -> None:
    raw = _profiled({"keep": ["id", "status", "contact"], "redact": {"contact.phone": "drop"}})
    raw["fetch"].update(text_path="$.status", author_path="$.contact.email")
    reader = _reader(_upstream(), raw)
    await _listed(reader)
    document = await reader.fetch("d1", deadline=_deadline())
    assert (document.text, document.mime_type) == ("open", "text/plain")
    assert document.author == "Pat@Example.com"
    assert reader.field_counts.fields_dropped == 1
    assert reader.field_counts.redactions == {"drop": 1}


async def test_a_record_the_profile_cannot_be_applied_to_is_refused() -> None:
    upstream = _upstream()
    upstream.pages["d1"]["contact"] = "Pat@Example.com"
    raw = _profiled({"keep": ["id", "contact"], "redact": {"contact.email": "domain"}})
    reader = _reader(upstream, raw)
    await _listed(reader)
    with pytest.raises(ReaderError) as refused:
        await reader.fetch("d1", deadline=_deadline())
    assert refused.value.code == "profile_refused"
    assert reader.field_counts == FieldCounts()


async def test_a_removal_check_counts_nothing_for_the_turn() -> None:
    """Fails when a removal check, which reads the record through the profile to tell
    that it is present, adds what the profile did to the counts of the turn's fetches."""
    raw = _profiled()
    gone = {"is_error": True, "text_prefix": "gone"}
    raw["removed"] = {"mode": "fetch_not_found", "not_found": gone}
    reader = _reader(_upstream(), raw)
    await _listed(reader)
    await reader.fetch("d1", deadline=_deadline())
    fetched = copy.deepcopy(reader.field_counts)
    assert fetched == FieldCounts(fields_dropped=2, redactions=Counter(domain=1))
    assert await reader.removed("d2", deadline=_deadline()) == "present"
    assert reader.field_counts == fetched


def _engine(fields: dict[str, Any] | None = None) -> tuple[_Upstream, MappedReader]:
    upstream = _upstream()
    return upstream, _reader(upstream, _profiled(fields))


def _put_texts(server: _Server) -> str:
    return json.dumps(server.sent("put"))


async def test_nothing_the_profile_keeps_out_reaches_a_put() -> None:
    _, reader = _engine()
    server = _Server()
    report = await _turn(server, _Backend(reader))
    puts = server.sent("put")
    assert [put["document_id"] for put in puts] == ["d1", "d2"]
    assert all(put["payload"] == _RENDERED.format(id=put["document_id"]) for put in puts)
    assert all(put["title"] == put["document_id"] for put in puts)
    for left_out in _LEFT_OUT:
        assert left_out not in _put_texts(server), left_out
    counts = {
        **_NO_COUNTS,
        "listed": 2,
        "uploaded": 2,
        "fields_dropped": 4,
        "redactions_domain": 2,
        "redactions_mask": 0,
        "redactions_drop": 0,
        "profile_refused": 0,
    }
    assert report.counts == counts
    assert server.commits[-1]["counts"] == counts
    # Each copy's revision names the profile it was read through.
    tail = "~f" + reader.fields_digest[:16]
    assert all(put["revision"].endswith(tail) for put in puts)


async def test_an_unappliable_record_is_not_put_and_the_turn_goes_on() -> None:
    upstream, reader = _engine({"keep": ["id", "contact"], "redact": {"contact.email": "domain"}})
    upstream.pages["d1"]["contact"] = ["Pat@Example.com"]
    server = _Server()
    report = await _turn(server, _Backend(reader))
    assert [put["document_id"] for put in server.sent("put")] == ["d2"]
    assert report.outcome == "done"
    assert report.counts["profile_refused"] == 1
    assert report.counts["uploaded"] == 1 and report.counts["failed"] == 0
    assert report.counts["fields_dropped"] == 2
    assert "Pat@" not in _put_texts(server)


class _Parsed(_Upstream):
    """An upstream whose fetch answers its record as parsed from the wire, with no copy:
    a copy of a deep record would recurse as deep as it nests."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "get":
            return ToolResult(self.pages[arguments["id"]], [], False)
        return await super().call_tool(name, arguments, deadline=deadline)


async def test_a_record_nested_past_the_render_bound_is_not_put_and_the_turn_goes_on() -> None:
    """Fails when a kept value nested deeper than the interpreter recurses, which its
    parser admits, ends the turn and the worker with it, so every turn would stop at the
    same record, instead of refusing that one document `too_large`."""
    upstream = _Parsed()
    upstream.pages = {key: _record(key) for key in ("d1", "d2")}
    deep: Any = "x"
    for _ in range(1_200):
        deep = {"a": deep}
    upstream.pages["d1"]["contact"] = deep
    reader = _reader(upstream, _profiled({"keep": ["id", "contact"], "redact": {}}))
    server = _Server()
    report = await _turn(server, _Backend(reader))
    assert [put["document_id"] for put in server.sent("put")] == ["d2"]
    assert report.outcome == "done"
    assert report.counts["too_large"] == 1 and report.counts["uploaded"] == 1


class _Texts(_Upstream):
    """An upstream whose fetch answers its record as one JSON text block: `texts[id]`
    as written, else the record's JSON."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: dict[str, str] = {}

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "get":
            key = arguments["id"]
            return ToolResult(None, [self.texts.get(key, json.dumps(self.pages[key]))], False)
        return await super().call_tool(name, arguments, deadline=deadline)


def _texts(**written: str) -> _Texts:
    """Two records, `d1`'s JSON text with each key of `written` set to the number token
    written for it."""
    upstream = _Texts()
    upstream.pages = {key: _record(key) for key in ("d1", "d2")}
    record = json.dumps({**upstream.pages["d1"], **dict.fromkeys(written, "@")})
    for key, token in written.items():
        record = record.replace(f'"{key}": "@"', f'"{key}": {token}', 1)
    upstream.texts["d1"] = record
    return upstream


def _json_text(fields: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = _profiled(fields)
    raw["fetch"]["result"] = "json_text"
    return raw


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999", "-1e400"])
async def test_a_json_text_record_with_a_non_finite_number_is_not_put_and_the_turn_goes_on(
    token: str,
) -> None:
    """Fails when NaN or an infinity in a JSON text result, written as its token or as
    an exponent past the float range, ends the turn when the record is rendered, so
    every turn would stop at the same record, instead of failing that one document
    `protocol`."""
    reader = _reader(_texts(status=token), _json_text())
    with pytest.raises(ReaderError) as refused:
        await reader.fetch("d1", deadline=_deadline())
    assert refused.value.code == "protocol"
    server = _Server()
    report = await _turn(server, _Backend(reader))
    assert [put["document_id"] for put in server.sent("put")] == ["d2"]
    assert report.outcome == "done"
    assert report.counts["failed"] == 1 and report.counts["uploaded"] == 1


async def test_a_non_finite_number_the_rendering_does_not_write_is_read() -> None:
    """Fails when NaN or an infinity in a JSON text record refuses it though the text
    never writes the value: in a field the profile leaves out, or in a kept one when the
    text is read at a text path."""
    reader = _reader(_texts(notes="NaN"), _json_text())
    document = await reader.fetch("d1", deadline=_deadline())
    assert document.text == _RENDERED.format(id="d1")

    raw = _json_text({"keep": ["id", "status", "notes"], "redact": {}})
    raw["fetch"]["text_path"] = "$.notes"
    document = await _reader(_texts(status="1e999"), raw).fetch("d1", deadline=_deadline())
    assert document.text == "call back"


async def test_a_changed_profile_sends_every_document_again() -> None:
    server = _Server()
    _, reader = _engine()
    await _turn(server, _Backend(reader))
    _, reader = _engine()
    again = await _turn(server, _Backend(reader))
    assert again.counts["unchanged"] == 2 and again.counts["uploaded"] == 0

    _, reader = _engine({**_KEEP, "redact": {"contact.email": "mask"}})
    changed = await _turn(server, _Backend(reader))
    assert changed.counts["uploaded"] == 2 and changed.counts["redactions_mask"] == 2
    assert {copy["text"] for copy in server.copies.values()} == {
        "id: d1\nstatus: open\ncontact.email: masked",
        "id: d2\nstatus: open\ncontact.email: masked",
    }


async def test_each_commit_names_the_field_profile_its_reader_reads_through() -> None:
    """Fails when a commit of a turn whose reader reads through a field profile does not
    name that profile's digest, or one of a reader without a profile names other than
    '', so the server would mark a source whose field profile did not change; or when a
    turn that bound no reader names one, which would read as a profile removed."""
    server = _Server()
    _, reader = _engine()
    await _turn(server, _Backend(reader))
    assert {commit["fields_digest"] for commit in server.commits} == {reader.fields_digest}

    server = _Server()
    await _turn(server, _Backend(_reader(_upstream(), _raw())))
    assert {commit["fields_digest"] for commit in server.commits} == {""}

    server, backend = _Server(), _Backend(reader)
    backend.refusal = "reconnect_required"
    report = await _turn(server, backend)
    assert report.error == "reconnect_required"
    assert server.commits and all("fields_digest" not in commit for commit in server.commits)


class _Elsewhere(MappedReader):
    """A reader whose documents name another profile than the one it reads through."""

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        document = await super().fetch(document_id, deadline=deadline)
        return dataclasses.replace(document, fields_digest="0" * 64)


async def test_a_document_read_through_another_profile_is_not_put() -> None:
    upstream = _upstream()
    reader = _Elsewhere(_load(_profiled()), upstream, items=[], scope="space")
    server = _Server()
    report = await _turn(server, _Backend(reader))
    assert server.sent("put") == []
    assert report.counts["profile_refused"] == 2
