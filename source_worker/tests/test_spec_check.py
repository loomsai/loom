"""`loom-source-sync spec-check`: the offline checks of a read mapping and of a service
profile, what each finding names, and that the command reads only the files it is given."""

from __future__ import annotations

import copy
import json
import logging
import os
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from loom_source_worker import mapping_budget, spec_check, sync_main
from loom_source_worker.host import load_mappings
from loom_source_worker.mapping import digest, load
from loom_source_worker.mapping_budget import Rule
from loom_source_worker.service_backend import parse_profile
from loom_source_worker.spec_check import BUDGET, Finding, check_mapping, check_profile

_FIXTURES = Path(__file__).parent / "fixtures"
_V1_MAPPINGS = (
    _FIXTURES / "mapped" / "example" / "mapping.json",
    Path(__file__).parents[1] / "mappings" / "wiki.json",
)
_CANARY = "cnry-5e2a"
# A version 2 mapping of an HTTP pages API that the worker loads.
_MAPPING: dict[str, Any] = {
    "version": 2,
    "link_origins": ["https://pages.example.com"],
    "limits": {"max_result_bytes": 200_000, "max_text_bytes": 100_000, "max_pages_per_turn": 8},
    "fetch": {
        "http": {"path": ["v1", "pages", {"$value": "document_id"}]},
        "result": "structured",
        "id_path": "$.id",
        "title_path": "$.title",
        "text_path": "$.body",
        "link_path": "$.url",
        "modified_path": "$.updated_at",
        "media_type": "text/markdown",
    },
    "list": {
        "http": {
            "path": ["v1", "pages"],
            "query": {"token": {"$value": "cursor"}, "updated_since": {"$value": "since"}},
        },
        "result": "structured",
        "items_path": "$.data",
        "id_path": "$.id",
        "modified_path": "$.updated_at",
        "next_cursor_path": "$.next_token",
        "complete": True,
        "changed_since": True,
    },
    "removed": {"mode": "listing"},
}
_SITEMAP = {
    "reader": "sitemap",
    "origin": "https://docs.example.com",
    "max_pages": 500,
    "max_page_bytes": 400_000,
}


@pytest.fixture(autouse=True)
def _process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """The settings variable names a file that does not exist, and what `main` sets for
    its process is put back."""
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(tmp_path / "absent.json"))
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


def _mapping(**changed: Any) -> dict[str, Any]:
    mapping = copy.deepcopy(_MAPPING)
    mapping.update(changed)
    return mapping


def _file(tmp_path: Path, name: str, document: Any) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(document))
    return path


def _mapping_findings(document: Any) -> list[Finding]:
    mapping, findings = check_mapping(json.dumps(document).encode())
    assert (mapping is None) == bool(findings)
    return findings


def _profile_findings(document: Any) -> list[Finding]:
    profile, findings = check_profile(json.dumps(document).encode())
    assert (profile is None) == bool(findings)
    return findings


def _spec_check(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "spec-check", *arguments])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    code = exited.value.code
    assert isinstance(code, int)
    return code


def test_a_mapping_the_worker_loads_prints_its_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a version 2 mapping the worker loads, or the version 1 mappings it
    has always loaded, is refused, when the check prints anything but each file's
    digest, or when a profile cannot be checked alone. A tool argument named like a
    credential that holds a placeholder is no credential."""
    path = _file(tmp_path, "mapping.json", _MAPPING)
    assert _spec_check(monkeypatch, str(path)) == 0
    assert capsys.readouterr() == (f"ok {digest(load(path.read_bytes()))}  {path}\n", "")
    for v1 in _V1_MAPPINGS:
        assert check_mapping(v1.read_bytes())[1] == []

    profile = _file(tmp_path, "profile.json", _SITEMAP)
    assert _spec_check(monkeypatch, str(path), "--profile", str(profile)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1] == f"ok {parse_profile(profile.read_bytes()).digest}  {profile}"
    assert _spec_check(monkeypatch, "--profile", str(profile)) == 0
    assert capsys.readouterr().out.splitlines() == out[1:]
    assert _spec_check(monkeypatch) == 2
    assert "name a MAPPING, a --profile FILE or both" in capsys.readouterr().err


def test_each_missing_field_is_named_by_its_json_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a missing field is not named by its path, or two are named in one line."""
    mapping = _mapping()
    del mapping["list"]["items_path"]
    path = _file(tmp_path, "mapping.json", mapping)
    assert _spec_check(monkeypatch, str(path)) == 1
    assert capsys.readouterr().out == f"{path}: $.list.items_path: Field required (missing)\n"

    del mapping["limits"]
    path.write_text(json.dumps(mapping))
    assert _spec_check(monkeypatch, str(path)) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{path}: $.limits: Field required (missing)",
        f"{path}: $.list.items_path: Field required (missing)",
    ]


def test_a_mapping_over_the_complexity_budget_names_the_rule() -> None:
    """Fails when a follow-up two hops from the fetch, or a GraphQL mutation, is not
    refused by its rule at its key path."""
    comments = {"name": "comments", "call": {"path": ["v1", "comments"]}}
    authors = {
        "name": "authors",
        "call": {
            "path": ["v1", "users"],
            "query": {"id": {"$from": {"call": "comments", "path": "$.author"}}},
        },
    }
    hops = _mapping()
    hops["fetch"]["follow_ups"] = [comments, authors]
    assert _mapping_findings(hops) == [
        Finding(
            "$.fetch.follow_ups[1].call.query.id",
            BUDGET["follow_up_hops"],
            "budget:follow_up_hops",
        )
    ]

    mutation = _mapping()
    mutation["list"]["http"] = {
        "method": "POST",
        "path": ["graphql"],
        "read_post": True,
        "graphql": True,
        "body": {"query": "mutation { delete(id: 1) { ok } }"},
    }
    (finding,) = _mapping_findings(mutation)
    assert finding.line() == f"$.list.http.body.query: {BUDGET['read_only']} (budget:read_only)"


def test_every_rule_of_the_budget_has_its_text() -> None:
    assert set(BUDGET) == set(get_args(Rule))


def test_a_mapping_over_the_size_bound_is_refused_unparsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a file one byte over 65,536 is parsed, or not refused `too_large`."""

    def parsed(*_: object) -> None:
        raise AssertionError("the file was parsed")

    monkeypatch.setattr(spec_check, "_document", parsed)
    monkeypatch.setattr(spec_check, "load", parsed)
    path = tmp_path / "mapping.json"
    path.write_bytes(b"{" + b" " * 65_535 + b"}")
    assert _spec_check(monkeypatch, str(path)) == 1
    assert capsys.readouterr().out == f"{path}: $: {BUDGET['size']} (too_large)\n"


def test_a_credential_written_in_a_spec_is_named_and_never_echoed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a secret written under a credential's name, a value that starts with
    a PEM block, or a value a request carries that starts with an authorization scheme
    in any case, is not refused `credential_inline`, or when the output holds it. A
    request carries a call's path parts, query values, headers, body and tool arguments,
    the golden parameters and `enum` strings a live operation's call is filled with,
    and a profile's reader keys at any depth; a PEM block is refused in free text
    too."""
    mapping = _mapping()
    mapping["fetch"]["client_secret"] = _CANARY
    mapping["fetch"]["http"]["query"] = {"secret_key": _CANARY, "q": f"Bearer {_CANARY}"}
    mapping["fetch"]["http"]["headers"] = {
        "Authorization": f"Bearer {_CANARY}",
        "X-Api-Key": _CANARY,
        "Accept": f"bearer {_CANARY}",
        "X-Note": f"Basic {_CANARY}",
    }
    mapping["list"]["http"].update(
        method="POST",
        path=["v1", "pages", f"bearer {_CANARY}"],
        read_post=True,
        body={"filter": {"key": f"-----BEGIN EXAMPLE KEY-----\n{_CANARY}"}},
    )
    lookup = {"tool": "lookup", "definition_sha256": "0" * 64}
    arguments = {"authorization": f"Basic {_CANARY}", "filter": f"Basic {_CANARY}"}
    mapping["fetch"]["follow_ups"] = [{"name": "meta", "call": {**lookup, "arguments": arguments}}]
    pem = f"-----BEGIN EXAMPLE KEY-----\n{_CANARY}"
    mapping["denied"] = {"is_error": True, "text_prefix": pem}
    auth = {"type": "string", "maxLength": 200}
    scheme = {"type": "string", "maxLength": 200, "enum": ["none", f"Bearer {_CANARY}"]}
    query = {"auth": {"$param": "auth"}, "scheme": {"$param": "scheme"}}
    mapping["live_ops"] = [
        {
            "name": "search",
            "description": pem,
            "call": {"path": ["v1", "search"], "query": query},
            "parameters": {
                "type": "object",
                "properties": {"auth": auth, "scheme": scheme},
                "required": ["auth"],
                "additionalProperties": False,
            },
            "golden": {"auth": f"Bearer {_CANARY}"},
        }
    ]
    path = _file(tmp_path, "mapping.json", mapping)
    bearer = f"Bearer {_CANARY}"
    reader = {
        "token": _CANARY,
        "sitemap_path": bearer,
        "markdown_alternate": {"mode": "llms_txt", "index_path": bearer},
    }
    profile = _file(tmp_path, "profile.json", {**_SITEMAP, **reader})
    assert _spec_check(monkeypatch, str(path), "--profile", str(profile)) == 1
    out, err = capsys.readouterr()
    inline = "a credential's value: name a file the operator mounts instead (credential_inline)"
    for at in (
        "$.fetch.client_secret",
        "$.fetch.http.query.secret_key",
        "$.fetch.http.query.q",
        "$.fetch.http.headers.Authorization",
        "$.fetch.http.headers.X-Api-Key",
        "$.fetch.http.headers.Accept",
        "$.fetch.http.headers.X-Note",
        "$.fetch.follow_ups[0].call.arguments.authorization",
        "$.fetch.follow_ups[0].call.arguments.filter",
        "$.live_ops[0].golden.auth",
        "$.live_ops[0].parameters.properties.scheme.enum[1]",
        "$.live_ops[0].description",
        "$.denied.text_prefix",
        "$.list.http.path[2]",
        "$.list.http.body.filter.key",
    ):
        assert f"{path}: {at}: {inline}" in out
    for at in ("$.token", "$.sitemap_path", "$.markdown_alternate.index_path"):
        assert f"{profile}: {at}: {inline}" in out
    assert _CANARY not in out + err

    keys = {"note": pem, "drop_leading_blockquote_prefix": pem}
    found = {(f.path, f.code) for f in _profile_findings({**_SITEMAP, **keys})}
    assert {(f"$.{key}", "credential_inline") for key in keys} <= found


def test_text_no_request_carries_may_start_like_a_credential() -> None:
    """Fails when free text the format defines is refused `credential_inline` for
    starting with an authorization scheme's name: a matcher's `text_prefix`, an error
    state's `action`, a live operation's `description` or a parameter's, or the text a
    sitemap profile drops from the top of a page."""
    mapping = _mapping()
    mapping["error_states"] = [
        {
            "matcher": {"is_error": True, "text_prefix": "Bearer token expired"},
            "state": "needs_reconnect",
        },
        {
            "matcher": {"is_error": True, "text_prefix": "API disabled"},
            "state": "upstream_disabled",
            "action": "Basic plans: an admin turns the API on",
        },
    ]
    mapping["denied"] = {"is_error": True, "text_prefix": "Basic access only"}
    q = {"type": "string", "maxLength": 200, "description": "Basic words to look for"}
    mapping["live_ops"] = [
        {
            "name": "search",
            "description": "Basic search over pages",
            "call": {"path": ["v1", "search"], "query": {"q": {"$param": "q"}}},
            "parameters": {
                "type": "object",
                "properties": {"q": q},
                "required": ["q"],
                "additionalProperties": False,
            },
            "golden": {"q": "runbook"},
        }
    ]
    assert _mapping_findings(mapping) == []
    note = {
        **_SITEMAP,
        "markdown_alternate": {"mode": "suffix"},
        "drop_leading_blockquote_prefix": "Basic plan:",
    }
    assert _profile_findings(note) == []


def test_a_key_written_twice_is_named_by_its_json_path() -> None:
    """Fails when a key written twice in a mapping or a profile is not named by its
    JSON path, or its finding holds a value of the file."""
    listing = '"result": "structured", "items_path"'
    mapping = json.dumps(_MAPPING).replace(listing, f'"result": "{_CANARY}", {listing}')
    twice = Finding("$.list.result", "a key written twice", "invalid")
    assert check_mapping(mapping.encode()) == (None, [twice])
    profile = json.dumps({**_SITEMAP, "markdown_alternate": {"mode": "suffix"}})
    profile = profile.replace('"mode"', f'"mode": "{_CANARY}", "mode"')
    twice = Finding("$.markdown_alternate.mode", "a key written twice", "invalid")
    assert check_profile(profile.encode()) == (None, [twice])
    spaced = json.dumps(_SITEMAP)[:-1] + f', "max pages": "{_CANARY}", "max pages": 1}}'
    twice = Finding("$['max pages']", "a key written twice", "invalid")
    assert check_profile(spaced.encode()) == (None, [twice])


def test_a_profile_is_checked_by_its_format_and_its_reader() -> None:
    """Fails when a relative credential path, a table profile's relative password file,
    a reader this worker does not run or a reader key it does not take passes."""
    relative = {**_SITEMAP, "credential_file": "secrets/docs-token"}
    assert _profile_findings(relative) == [
        Finding(
            "$.credential_file",
            "a credential file is an absolute path beside an https origin",
            "invalid",
        )
    ]
    table = json.loads((_FIXTURES / "conformance_table" / "meets" / "spec.json").read_text())
    assert _profile_findings(table["profile"]) == []
    table["profile"]["password_file"] = "table-password"
    (finding,) = _profile_findings(table["profile"])
    assert (finding.path, finding.code) == ("$", "invalid")
    assert "absolute password file" in finding.message

    unknown = {**_SITEMAP, "reader": "pages"}
    (finding,) = _profile_findings(unknown)
    assert finding == Finding("$.reader", "this worker runs the readers sitemap, table", "invalid")
    extra = {**_SITEMAP, "sitemap_paths": ["/sitemap.xml"]}
    del extra["max_pages"]
    assert [f.line() for f in _profile_findings(extra)] == [
        "$.max_pages: Field required (missing)",
        "$.sitemap_paths: Extra inputs are not permitted (invalid)",
    ]


def test_a_field_profile_is_checked_as_the_worker_loads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a mapping's or a table profile's field profile that the worker refuses
    passes, when a refusal names a path by its text, or when a redaction of a record's
    field named like a credential, or an entry that starts like one, is refused as a
    credential."""
    kept = ["id", "title", "body", "url", "updated_at", "user"]
    fields = {"keep": kept, "redact": {"user.api_key": "drop", "user.email": "domain"}}
    path = _file(tmp_path, "mapping.json", _mapping(fields=fields))
    assert _spec_check(monkeypatch, str(path)) == 0
    assert capsys.readouterr().out == f"ok {digest(load(path.read_bytes()))}  {path}\n"

    fields["redact"][_CANARY] = "hash"
    path.write_text(json.dumps(_mapping(fields=fields)))
    assert _spec_check(monkeypatch, str(path)) == 1
    out, err = capsys.readouterr()
    assert out == (
        f"{path}: $.fields: fields: redact[2] names no form: domain, mask or drop (invalid)\n"
    )
    assert _CANARY not in out + err
    outside = _mapping(fields={"keep": kept[:1] + kept[2:]})
    assert [f.line() for f in _mapping_findings(outside)] == [
        "$: fields: fetch.title_path reads outside keep (invalid)"
    ]

    table = json.loads((_FIXTURES / "conformance_table" / "meets" / "spec.json").read_text())
    profile = table["profile"]
    profile["fields"] = {"keep": ["item_id", "title", "body"], "redact": {"title": "mask"}}
    assert _profile_findings(profile) == []
    profile["fields"]["redact"] = {"title": "mask", _CANARY: 7}
    (finding,) = _profile_findings(profile)
    assert finding == Finding(
        "$.fields", "fields: redact[1] names no form: domain, mask or drop", "invalid"
    )
    # A reader key no request carries: only the profile's own check reads its entries.
    profile["fields"] = {"keep": ["item_id", "title", f"Bearer {_CANARY}"]}
    assert [finding.path for finding in _profile_findings(profile)] == ["$.fields"]


def test_a_key_written_twice_in_a_field_profile_is_named_by_its_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a key a field profile writes twice is named by its text, in
    `spec-check`'s finding for a mapping or a table profile or in the refusal a host's
    load raises: a key under `fields` is a path of the upstream record, which may hold a
    token pasted by mistake."""
    kept = ["id", "title", "body", "url", "updated_at", "user"]
    pasted = json.dumps(f"user.{_CANARY}")
    fields = {"keep": kept, "redact": {f"user.{_CANARY}": "mask", "user.email": "drop"}}
    path = _file(tmp_path, "mapping.json", _mapping(fields=fields))
    path.write_text(path.read_text().replace('"user.email"', pasted))
    assert _spec_check(monkeypatch, str(path)) == 1
    out, err = capsys.readouterr()
    assert out == f"{path}: $.fields.redact: a key written twice (invalid)\n"
    assert _CANARY not in out + err
    with pytest.raises(ValueError) as refused:
        load_mappings(tmp_path)
    assert str(refused.value) == (
        "mapping mapping.json is refused: a key written twice at fields.redact"
    )

    # A key the profile's own object writes twice is named by that object alone.
    text = json.dumps(_mapping(fields={"keep": kept, "x": 1, "y": 2}))
    path.write_text(text.replace('"x"', pasted).replace('"y"', pasted))
    assert _spec_check(monkeypatch, str(path)) == 1
    out, err = capsys.readouterr()
    assert out == f"{path}: $.fields: a key written twice (invalid)\n"
    assert _CANARY not in out + err

    table = json.loads((_FIXTURES / "conformance_table" / "meets" / "spec.json").read_text())
    profile = {**table["profile"], "fields": {"keep": ["item_id", "title", "body"]}}
    redact = f'"redact": {{{pasted}: "mask", {pasted}: "drop"}}, "keep"'
    path = _file(tmp_path, "profile.json", profile)
    path.write_text(path.read_text().replace('"keep"', redact))
    assert _spec_check(monkeypatch, "--profile", str(path)) == 1
    out, err = capsys.readouterr()
    assert out == f"{path}: $.fields.redact: a key written twice (invalid)\n"
    assert _CANARY not in out + err


def test_a_key_a_field_profile_does_not_have_is_named_by_its_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a key written once beside `keep` and `redact` is named by its text, in
    `spec-check`'s finding for a mapping or a table profile or in the refusal a host's
    load raises: it may be a path of the upstream record, pasted with a token in it."""
    kept = ["id", "title", "body", "url", "updated_at", "user"]
    refused = "fields: a field profile holds only keep and redact"
    path = _file(tmp_path, "mapping.json", _mapping(fields={"keep": kept, f"user.{_CANARY}": 1}))
    assert _spec_check(monkeypatch, str(path)) == 1
    out, err = capsys.readouterr()
    assert out == f"{path}: $.fields: {refused} (invalid)\n"
    assert _CANARY not in out + err
    with pytest.raises(ValueError) as refused_load:
        load_mappings(tmp_path)
    assert _CANARY not in str(refused_load.value)
    assert f"\nfields\n  Value error, {refused} " in str(refused_load.value)

    table = json.loads((_FIXTURES / "conformance_table" / "meets" / "spec.json").read_text())
    profile = {**table["profile"], "fields": {"keep": ["item_id"], f"user.{_CANARY}": "drop"}}
    path = _file(tmp_path, "profile.json", profile)
    assert _spec_check(monkeypatch, "--profile", str(path)) == 1
    out, err = capsys.readouterr()
    assert out == f"{path}: $.fields: {refused} (invalid)\n"
    assert _CANARY not in out + err


def test_a_profiles_conformance_block_is_checked_by_its_keys() -> None:
    """Fails when a malformed `conformance` block is one finding with no key path, as
    against a finding for each key the block's format refuses."""
    claimed = {**_SITEMAP, "conformance": {"words": [], "fixture": "/var/fixtures"}}
    assert [f.line() for f in _profile_findings(claimed)] == [
        "$.conformance.fixture: Extra inputs are not permitted (invalid)",
        "$.conformance.words: Tuple should have at least 1 item after validation, not 0 (invalid)",
    ]


def test_every_check_names_a_key_in_one_form() -> None:
    """Fails when the budget writes the path of a key that holds a space otherwise than
    the format and the credential rule write it."""
    mapping = _mapping()
    mapping["fetch"]["http"]["query"] = {"page size": "{{size}}", "api token": _CANARY}
    mapping["fetch"]["page size"] = 2
    assert [(f.path, f.code) for f in _mapping_findings(mapping)] == [
        ("$.fetch.http.query['api token']", "credential_inline"),
        ("$.fetch.http.query['page size']", "budget:expressions"),
    ]
    del mapping["fetch"]["http"]["query"]
    assert [(f.path, f.code) for f in _mapping_findings(mapping)] == [
        ("$.fetch['page size']", "invalid")
    ]


def test_each_file_is_parsed_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the digest a check prints is taken by parsing its file again."""
    calls: list[str] = []

    def counted(name: str, parse: Any) -> Any:
        def call(raw: bytes) -> Any:
            calls.append(name)
            return parse(raw)

        return call

    monkeypatch.setattr(spec_check, "load", counted("mapping", load))
    monkeypatch.setattr(spec_check, "parse_profile", counted("profile", parse_profile))
    mapping = _file(tmp_path, "mapping.json", _MAPPING)
    profile = _file(tmp_path, "profile.json", _SITEMAP)
    assert _spec_check(monkeypatch, str(mapping), "--profile", str(profile)) == 0
    assert calls == ["mapping", "profile"]
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_a_union_names_only_the_closest_member() -> None:
    """Fails when a follow-up whose HTTP call holds one unknown key is also told every
    key a tool call lacks."""
    mapping = _mapping()
    mapping["fetch"]["follow_ups"] = [
        {"name": "comments", "call": {"path": ["v1", "comments"], "retry": 2}}
    ]
    assert _mapping_findings(mapping) == [
        Finding("$.fetch.follow_ups[0].call.retry", "Extra inputs are not permitted", "invalid")
    ]


def test_a_file_that_is_no_json_or_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when bad JSON is not named at its line, or an unreadable file exits other
    than 2."""
    path = tmp_path / "mapping.json"
    path.write_text('{"version": 2,\n "limits": }')
    assert _spec_check(monkeypatch, str(path)) == 1
    assert capsys.readouterr().out == f"{path}: $: not JSON: Expecting value at line 2 (invalid)\n"
    assert _spec_check(monkeypatch, str(tmp_path / "absent.json")) == 2
    assert "absent.json cannot be read" in capsys.readouterr().err


def test_a_file_nested_too_deep_is_one_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a mapping or a profile nested deeper than a check reads is not one
    finding at `$`, whichever step of the check reaches the depth: the credential
    check, the mapping budget's parse or the profile's; or when another refusal of the
    mapping format is reported as nested too deep."""
    deep = b'{"x": ' + b"[" * 5_000 + b"]" * 5_000 + b"}"
    too_deep = Finding("$", "the document nests too deep", "invalid")
    assert check_mapping(deep) == check_profile(deep) == (None, [too_deep])

    def recursed(*_: object) -> None:
        raise RecursionError

    monkeypatch.setattr(mapping_budget, "loads_once", recursed)
    assert check_mapping(json.dumps(_MAPPING).encode()) == (None, [too_deep])
    monkeypatch.setattr(spec_check, "parse_profile", recursed)
    assert check_profile(json.dumps(_SITEMAP).encode()) == (None, [too_deep])

    def refused(*_: object) -> None:
        raise ValueError("a rule of the format")

    monkeypatch.setattr(spec_check, "load", refused)
    other = Finding("$", "a rule of the format", "invalid")
    assert check_mapping(json.dumps(_MAPPING).encode()) == (None, [other])


def test_the_check_reads_no_settings_file_and_opens_no_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the check needs the settings file, opens a connection, builds an
    HTTP client, or opens the credential file a profile names, which an operator's
    laptop does not have."""

    def no_socket(*_: object, **__: object) -> None:
        raise AssertionError("a socket was opened")

    def no_client(*_: object, **__: object) -> None:
        raise AssertionError("an HTTP client was built")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(httpx, "AsyncClient", no_client)
    monkeypatch.setattr(socket, "create_connection", no_socket)
    table = json.loads((_FIXTURES / "conformance_table" / "meets" / "spec.json").read_text())
    assert not Path(table["profile"]["password_file"]).exists()
    mapping = _file(tmp_path, "mapping.json", _MAPPING)
    profile = _file(tmp_path, "profile.json", table["profile"])
    assert _spec_check(monkeypatch, str(mapping), "--profile", str(profile)) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == ["ok", "ok"]
