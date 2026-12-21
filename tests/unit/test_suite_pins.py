"""The evidence pins of a regression suite's cases: which pins a publish refuses before
any read, which it keeps as stored and which it resolves, what a revision stores, and
which cases drifted."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_suites import SuiteCase, SuitePin
from server.knowledge.app import suite_pins as pin_reads
from server.knowledge.domain import suite_pins, suites
from server.knowledge.domain.suite_pins import Current

_DOC = ("document_revision", "handbook/refunds.md", "")
_KEY = ("memory_version", "billing/refunds", "")
_FILE = ("commit", "", "src/billing.py")
_SHA_A, _SHA_B = "a" * 64, "b" * 64
_COMMIT = "c" * 40


def _pin(kind: str, key: str = "", path: str = "", **fields: str) -> dict[str, str]:
    pin = {"kind": kind, "namespace": "", "key": key, "path": path}
    return {**pin, "revision": "", "digest": "", **fields}


def _case(case_id: str, *pins: dict[str, str]) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "kind": "expect",
        "prompt": "What is the refund window?",
        "expectation": "30 days",
        "withdrawn": "",
        "origin": [],
        "pins": list(pins),
    }


def _refusal(case: dict[str, Any], namespace: str = "team") -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        suite_pins.check_pins([case], namespace)
    return refused.value


def test_a_pin_of_the_suites_namespace_or_with_none_is_accepted() -> None:
    cases = [
        _case("a", _pin(*_DOC), _pin(*_KEY, namespace="team")),
        _case("b", _pin(*_FILE)),
        _case("c"),
    ]
    suite_pins.check_pins(cases, "team")


def test_a_pin_of_another_namespace_is_refused_before_any_read() -> None:
    refused = _refusal(_case("a", _pin(*_DOC), _pin(*_KEY, namespace="other")))
    assert refused.extra["reason"] == "pin_outside_namespace"
    assert refused.extra["field"] == "pins[1].namespace"
    assert refused.extra["case_id"] == "a"
    assert str(refused).startswith("case 'a': ")


@pytest.mark.parametrize(
    ("pin", "field"),
    [
        (_pin("document_revision"), "pins[0].key"),
        (_pin("memory_version", path="src/a.py"), "pins[0].key"),
        (_pin("commit", key="src/a.py"), "pins[0].path"),
        (_pin("document_revision", key="a.md", path="a.md"), "pins[0].path"),
        (_pin("commit", key="k", path="src/a.py"), "pins[0].key"),
    ],
)
def test_a_pin_without_its_kinds_field_or_with_the_other_is_refused(
    pin: dict[str, str], field: str
) -> None:
    refused = _refusal(_case("a", pin))
    assert (refused.extra["reason"], refused.extra["field"]) == ("pin_shape", field)


def test_a_pin_that_repeats_one_of_its_case_is_refused() -> None:
    again = _pin(*_DOC, revision="3")
    refused = _refusal(_case("a", _pin(*_DOC), _pin(*_KEY), again))
    assert (refused.extra["reason"], refused.extra["field"]) == ("pin_repeated", "pins[2]")
    # the same item pinned by two cases is two pins
    suite_pins.check_pins([_case("a", _pin(*_DOC)), _case("b", _pin(*_DOC))], "team")


def test_a_case_without_pins_stores_the_text_a_build_without_them_stores() -> None:
    """Fails when a case with no pins stores a `pins` key: every published revision
    would change its text, and a build without pins would serve the key."""
    case = _case("a")
    without = {name: value for name, value in case.items() if name != "pins"}
    assert suite_pins.stored(case) == without
    assert suites.canonical([suite_pins.stored(case)]) == suites.canonical([without])


def test_a_stored_pin_names_the_suites_own_namespace_by_an_empty_one() -> None:
    case = _case("a", _pin(*_KEY, namespace="team", revision="7", digest=_SHA_A))
    (pin,) = suite_pins.stored(case)["pins"]
    assert pin == _pin(*_KEY, revision="7", digest=_SHA_A)


def test_a_stored_cases_pins_are_sorted_by_what_they_name() -> None:
    """Fails when a file that only reorders a case's pins stores another text: the
    publish would write a revision and leave every recorded set `outdated`."""
    pins = [_pin(*_KEY), _pin(*_FILE), _pin(*_DOC)]
    stored = suite_pins.stored(_case("a", *pins))
    assert [suite_pins.ref(pin) for pin in stored["pins"]] == sorted([_KEY, _FILE, _DOC])
    reordered = suite_pins.stored(_case("a", *reversed(pins)))
    assert suites.canonical([reordered]) == suites.canonical([stored])


def test_a_pin_with_its_stored_revision_is_kept_as_stored_with_no_read() -> None:
    """A republish of what `get` served keeps each pin, digest included: an unchanged
    suite resolves nothing, and a drifted pin stays drifted."""
    held = _pin(*_DOC, revision="4", digest=_SHA_A)
    head = [_case("a", held, _pin(*_KEY, revision="9", digest=_SHA_B))]
    # as a CLI edits it: the digest dropped, the revision kept
    sent = [_case("a", _pin(*_DOC, revision="4"), _pin(*_KEY, revision="9"))]
    planned, wanted = suite_pins.plan(sent, head)
    assert wanted == []
    assert planned == head


def test_a_pin_with_no_revision_another_revision_or_no_stored_twin_is_resolved() -> None:
    head = [_case("a", _pin(*_DOC, revision="4", digest=_SHA_A))]
    sent = [
        _case("a", _pin(*_DOC), _pin(*_KEY, revision="9")),  # re-pinned, and new
        _case("b", _pin(*_DOC, revision="4")),  # the same item, but not this case's pin
        _case("c", _pin(*_FILE, revision="5")),  # a revision the head does not hold
    ]
    planned, wanted = suite_pins.plan(sent, head)
    assert wanted == [("a", 0, _DOC), ("a", 1, _KEY), ("b", 0, _DOC), ("c", 0, _FILE)]
    assert [case["pins"] for case in planned] == [case["pins"] for case in sent]


def test_a_resolved_pin_stores_the_current_revision_and_digest() -> None:
    now = Current("12", _SHA_B)
    assert suite_pins.resolved("a", 0, _pin(*_KEY), now) == _pin(
        *_KEY, revision="12", digest=_SHA_B
    )
    # the current revision asked for by name
    assert suite_pins.resolved("a", 0, _pin(*_KEY, revision="12"), now)["digest"] == _SHA_B


def test_a_pin_of_no_item_is_not_found_and_of_another_revision_is_not_current() -> None:
    with pytest.raises(ValidationError) as missing:
        suite_pins.resolved("a", 1, _pin(*_FILE), None)
    assert (missing.value.extra["reason"], missing.value.extra["field"]) == (
        "pin_not_found",
        "pins[1].path",
    )
    assert "names no indexed file of this namespace" in str(missing.value)
    with pytest.raises(ValidationError) as stale:
        suite_pins.resolved("a", 0, _pin(*_FILE, revision=_COMMIT), Current("d" * 40, _SHA_A))
    assert (stale.value.extra["reason"], stale.value.extra["field"]) == (
        "pin_not_current",
        "pins[0].revision",
    )


def test_a_case_drifts_when_an_item_it_pins_changed_or_is_gone() -> None:
    cases = [
        _case("same", _pin(*_DOC, revision="4", digest=_SHA_A)),
        _case("changed", _pin(*_KEY, revision="9", digest=_SHA_A)),
        _case("gone", _pin(*_FILE, revision=_COMMIT, digest=_SHA_A)),
        _case("unpinned"),
    ]
    # a new revision with the same digest is no drift
    current = {_DOC: Current("5", _SHA_A), _KEY: Current("10", _SHA_B)}
    assert suite_pins.drifted(cases, current) == ["changed", "gone"]
    assert suite_pins.pinned(cases) == {
        _DOC: {"4": _SHA_A},
        _KEY: {"9": _SHA_A},
        _FILE: {_COMMIT: _SHA_A},
    }


def _reads(monkeypatch: pytest.MonkeyPatch, held: dict[str, dict[str, Current]]) -> list[Any]:
    """Each item store's read answers from `held` by kind, recording what it was asked."""
    asked: list[Any] = []

    def _read(kind: str) -> Any:
        async def read(org: str, namespace: str, names: dict[str, Any]) -> dict[str, Current]:
            asked.append((kind, org, namespace, sorted(names)))
            return {name: held[kind][name] for name in names if name in held.get(kind, {})}

        return read

    monkeypatch.setattr(pin_reads, "_READS", {kind: _read(kind) for kind in pin_reads._READS})
    return asked


@pytest.mark.asyncio
async def test_a_publish_resolves_each_pin_with_one_read_a_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _reads(
        monkeypatch,
        {
            "document_revision": {_DOC[1]: Current("4", _SHA_A)},
            "memory_version": {_KEY[1]: Current("9", _SHA_B)},
        },
    )
    sent = [_case("a", _pin(*_DOC), _pin(*_KEY, namespace="team")), _case("b", _pin(*_DOC))]
    out = await pin_reads.resolve("acme", "team", sent, [])
    assert sorted(asked) == [
        ("document_revision", "acme", "team", [_DOC[1]]),
        ("memory_version", "acme", "team", [_KEY[1]]),
    ]
    assert out == [
        _case(
            "a",
            _pin(*_DOC, revision="4", digest=_SHA_A),
            _pin(*_KEY, revision="9", digest=_SHA_B),
        ),
        _case("b", _pin(*_DOC, revision="4", digest=_SHA_A)),
    ]


@pytest.mark.asyncio
async def test_a_pin_of_a_missing_item_refuses_the_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    _reads(monkeypatch, {"memory_version": {}})
    with pytest.raises(ValidationError) as refused:
        await pin_reads.resolve("acme", "team", [_case("a", _pin(*_KEY))], [])
    assert refused.value.extra["reason"] == "pin_not_found"
    assert str(refused.value) == "case 'a': `pins[0].key` names no memory key of this namespace"


@pytest.mark.asyncio
async def test_a_revision_without_pins_reads_no_item(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _reads(monkeypatch, {})
    assert await pin_reads.drifted_ids("acme", "team", [_case("a"), _case("b")]) == []
    assert await pin_reads.resolve("acme", "team", [_case("a")], []) == [
        suite_pins.stored(_case("a"))
    ]
    assert asked == []


@pytest.mark.asyncio
async def test_drift_is_read_from_the_pins_of_each_suites_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One read of the pins the named revisions hold, one read a kind of their items,
    and only the suites with a drifted case answered."""
    pins_asked: list[Any] = []

    async def _pinned(org: str, namespace: str, revisions: dict[str, int], **_k: Any) -> Any:
        pins_asked.append((org, namespace, revisions))
        return {
            "billing": [
                _case("ok", _pin(*_DOC, revision="4", digest=_SHA_A)),
                _case("moved", _pin(*_KEY, revision="9", digest=_SHA_A)),
            ],
            "returns": [_case("ok", _pin(*_DOC, revision="4", digest=_SHA_A))],
        }

    monkeypatch.setattr(pin_reads.suite_stores, "pinned_cases", _pinned)
    asked = _reads(
        monkeypatch,
        {
            "document_revision": {_DOC[1]: Current("4", _SHA_A)},
            "memory_version": {_KEY[1]: Current("10", _SHA_B)},
        },
    )
    drift = await pin_reads.drift_by_suite("acme", "team", {"billing": 3, "returns": 1})
    assert drift == {"billing": frozenset({"moved"})}
    assert pins_asked == [("acme", "team", {"billing": 3, "returns": 1})]
    assert len(asked) == 2


@pytest.mark.asyncio
async def test_a_document_pin_reads_the_served_heads_of_the_namespace_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the document read skips the read that leaves out the copies no read
    serves, or keeps a user's document: either would make a pin's answer differ from
    what a reader of the namespace is served."""
    from server.knowledge.store.documents import DocumentHead

    asked: list[Any] = []

    async def _heads(org: str, namespace: str, uris: list[str]) -> dict[str, DocumentHead]:
        asked.append((org, namespace, uris))
        return {
            "handbook/refunds.md": DocumentHead(3, _SHA_A, "-", 7),
            "handbook/mine.md": DocumentHead(1, _SHA_B, "u-1", 2),
        }

    monkeypatch.setattr(pin_reads.document_reads, "document_heads", _heads)
    uris = ["handbook/refunds.md", "handbook/mine.md"]
    current = await pin_reads._documents("acme", "team", dict.fromkeys(uris, {}))
    assert current == {"handbook/refunds.md": Current("7", _SHA_A)}
    assert asked == [("acme", "team", uris)]


@pytest.mark.asyncio
async def test_a_file_pin_stores_the_indexed_commit_and_drifts_when_the_blob_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `commit` pin stores the blob as its revision or the commit as its
    digest, reads a file the index does not hold as current, or drifts on a re-index at
    a new commit with the same blob, or not on a new blob."""
    indexed = {
        "src/billing.py": {"lang": "python", "indexed_commit": _COMMIT, "blob_sha": "d" * 40}
    }
    asked: list[tuple[str, str, list[str]]] = []

    class _Repo:
        async def file_rows_for_paths(
            self, org: str, ns: str, paths: list[str]
        ) -> dict[str, dict[str, Any]]:
            asked.append((org, ns, paths))
            return {path: indexed[path] for path in paths if path in indexed}

    monkeypatch.setattr(pin_reads.memory_links, "CodeRepo", _Repo)
    paths = ["src/billing.py", "src/gone.py"]
    assert await pin_reads._files("acme", "team", dict.fromkeys(paths, {})) == {
        "src/billing.py": Current(_COMMIT, "d" * 40)
    }
    assert asked == [("acme", "team", paths)]

    (case,) = await pin_reads.resolve("acme", "team", [_case("a", _pin(*_FILE))], [])
    assert case["pins"] == [_pin(*_FILE, revision=_COMMIT, digest="d" * 40)]
    assert await pin_reads.drifted_ids("acme", "team", [case]) == []
    indexed["src/billing.py"] = {**indexed["src/billing.py"], "indexed_commit": "e" * 40}
    assert await pin_reads.drifted_ids("acme", "team", [case]) == []
    indexed["src/billing.py"] = {**indexed["src/billing.py"], "blob_sha": "f" * 40}
    assert await pin_reads.drifted_ids("acme", "team", [case]) == ["a"]


@pytest.mark.asyncio
async def test_items_are_read_in_bounded_batches_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch is cut past the bound, or when two reads run at once: the pins
    of one revision reach 1,600 items, read inside a write's gate."""
    held = {
        "memory_version": {"k0000": Current("1", _SHA_A)},
        "commit": {"a.py": Current(_COMMIT, "d" * 40)},
    }
    asked: list[tuple[str, int]] = []
    running = 0

    def _read(kind: str) -> Any:
        async def read(org: str, namespace: str, names: dict[str, Any]) -> dict[str, Current]:
            nonlocal running
            running += 1
            assert running == 1, "two item reads ran at once"
            await asyncio.sleep(0)
            running -= 1
            asked.append((kind, len(names)))
            return {name: held[kind][name] for name in names if name in held.get(kind, {})}

        return read

    monkeypatch.setattr(pin_reads, "_READS", {kind: _read(kind) for kind in pin_reads._READS})
    refs: dict[Any, dict[str, str]] = {
        ("memory_version", f"k{i:04d}", ""): {} for i in range(pin_reads._BATCH + 1)
    }
    refs[("commit", "", "a.py")] = {}
    assert await pin_reads.current_of("acme", "team", refs) == {
        ("memory_version", "k0000", ""): Current("1", _SHA_A),
        ("commit", "", "a.py"): Current(_COMMIT, "d" * 40),
    }
    batches = [("commit", 1), ("memory_version", 1), ("memory_version", pin_reads._BATCH)]
    assert sorted(asked) == batches


@pytest.mark.asyncio
async def test_a_memory_pin_reads_the_namespaces_own_served_rows_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the memory read behind a pin keeps a row of a user or of a session, a
    row graded `high` or a row no read serves, in either store: a pin's answer would then
    depend on rows a reader of the namespace is not served."""
    from server.core import pg
    from server.memory import store as memory_repo
    from server.memory.app.handlers import namespace_rows_by_keys
    from tests.unit.ch_fake import RecordingCH

    ch = RecordingCH().on("FROM loom.memory FINAL", []).install(monkeypatch)
    assert await namespace_rows_by_keys("acme", "team", ["billing/refunds"]) == []
    for locate in ch.statements("FROM loom.memory FINAL"):
        assert "user_id = {scope_uid:String}" in locate.sql
        assert "session_id = {scope_sid:String}" in locate.sql
        assert (locate.params["scope_uid"], locate.params["scope_sid"]) == ("-", "-")
        assert "sensitivity != 'high'" in locate.sql and "{agent:String}" not in locate.sql

    fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def _fetch(sql: str, *args: Any) -> list[Any]:
        fetched.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    assert await namespace_rows_by_keys("acme", "team", ["billing/refunds"]) == []
    ((sql, args),) = fetched
    assert "user_id = $4 AND session_id = $5" in sql and args[3:5] == ("-", "-")
    assert "row->>'sensitivity' IS DISTINCT FROM 'high'" in sql and "agent = $" not in sql

    async def _rows(*_a: Any, **_k: Any) -> list[Any]:
        statuses = {"a": "active", "b": "proposed", "c": "conflicted", "d": "superseded"}
        return [SimpleNamespace(memory_key=k, status=s) for k, s in statuses.items()]

    monkeypatch.setattr(memory_repo, "get_many_by_keys", _rows)
    served = await namespace_rows_by_keys("acme", "team", ["a", "b", "c", "d"])
    assert [row.memory_key for row in served] == ["a", "c"]


@pytest.mark.asyncio
async def test_a_drift_read_fetches_only_the_values_of_rows_that_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a drift read fetches the value of a row still at the version its pins
    stored, or skips the fetch of a row at another version or redacted at the same one
    (a redaction rewrites a version in place), or when a publish's resolution, which
    stores no digest yet, or a read under the Postgres authority, whose heads come whole
    either way, reads anything but the values."""
    from server.core.hashing import served_content_sha256
    from server.memory.app import handlers

    heads = {"same": (7, False), "moved": (9, False), "redacted": (7, True)}
    asked: list[tuple[str, list[str]]] = []

    async def _heads(org: str, namespace: str, keys: list[str]) -> dict[str, tuple[int, bool]]:
        asked.append(("versions", sorted(keys)))
        return {key: heads[key] for key in keys if key in heads}

    async def _rows(org: str, namespace: str, keys: list[str]) -> list[Any]:
        asked.append(("values", sorted(keys)))
        return [SimpleNamespace(memory_key=k, version=heads[k][0], value={"k": k}) for k in keys]

    monkeypatch.setattr(handlers, "namespace_head_versions", _heads)
    monkeypatch.setattr(handlers, "namespace_rows_by_keys", _rows)
    stored = {key: {"7": _SHA_A} for key in ("same", "moved", "redacted", "gone")}
    assert await pin_reads._memories("acme", "team", stored) == {
        "same": Current("7", _SHA_A),
        "moved": Current("9", served_content_sha256({"k": "moved"})),
        "redacted": Current("7", served_content_sha256({"k": "redacted"})),
    }
    keys = ["gone", "moved", "redacted", "same"]
    assert asked == [("versions", keys), ("values", ["moved", "redacted"])]
    asked.clear()
    resolved = await pin_reads._memories("acme", "team", {"same": {}})
    assert resolved == {"same": Current("7", served_content_sha256({"k": "same"}))}
    assert asked == [("values", ["same"])]
    asked.clear()

    async def _postgres(org: str, namespace: str, keys: list[str]) -> None:
        asked.append(("versions", sorted(keys)))

    # The version read answers None under the Postgres authority.
    monkeypatch.setattr(handlers, "namespace_head_versions", _postgres)
    under_pg = await pin_reads._memories("acme", "team", {"same": {"7": _SHA_A}})
    assert under_pg == {"same": Current("7", served_content_sha256({"k": "same"}))}
    assert asked == [("versions", ["same"]), ("values", ["same"])]


@pytest.mark.asyncio
async def test_the_version_read_picks_the_row_the_value_read_picks_with_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of a pinned key's version filters or picks other rows than the
    locate of its value, or selects any part of a value, or reads ClickHouse under the
    Postgres authority, whose rows a ClickHouse copy can trail: a pin would then be
    compared with a row the value read does not serve."""
    from server.core import pg
    from server.memory.app.handlers import namespace_head_versions, namespace_rows_by_keys
    from tests.unit.ch_fake import RecordingCH

    rows = [
        {"memory_key": "a", "version": 7, "redacted": 0, "status": "active"},
        {"memory_key": "b", "version": 8, "redacted": 1, "status": "conflicted"},
        {"memory_key": "c", "version": 9, "redacted": 0, "status": "proposed"},
    ]
    ch = RecordingCH().on("FROM loom.memory FINAL", rows).install(monkeypatch)
    versions = await namespace_head_versions("acme", "team", ["a", "b", "c"])
    assert versions == {"a": (7, False), "b": (8, True)}
    (version_read,) = ch.statements("FROM loom.memory FINAL")
    assert "value" not in version_read.sql.split("FROM", 1)[0]

    ch = RecordingCH().on("FROM loom.memory FINAL", []).install(monkeypatch)
    assert await namespace_rows_by_keys("acme", "team", ["a", "b", "c"]) == []
    value_locate = ch.statements("FROM loom.memory FINAL")[0]
    # Everything after the column list is the same statement with the same parameters.
    assert version_read.sql.split("FROM", 1)[1] == value_locate.sql.split("FROM", 1)[1]
    assert version_read.params == value_locate.params

    ch = RecordingCH().install(monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await namespace_head_versions("acme", "team", ["a", "b", "c"]) is None
    assert ch.calls == []


def test_a_stored_case_parses_back_with_its_pins() -> None:
    case = suite_pins.stored(_case("a", _pin(*_KEY, revision="9", digest=_SHA_A)))
    (parsed,) = json.loads(suites.canonical([case]))
    assert parsed["pins"] == [_pin(*_KEY, revision="9", digest=_SHA_A)]


def test_a_stored_pin_of_each_kind_is_served_back() -> None:
    """Fails when `get` cannot serve a pin a publish stored: a file's digest is its git
    blob id, 40 hex characters, and a document's or a memory value's is a SHA-256."""
    pins = [
        _pin(*_FILE, revision=_COMMIT, digest="d" * 40),
        _pin(*_DOC, revision="4", digest=_SHA_A),
        _pin(*_KEY, revision="18446744073709551615", digest=_SHA_B),
    ]
    case = SuiteCase.model_validate(suite_pins.stored(_case("a", *pins)))
    assert [pin.model_dump() for pin in case.pins] == pins
    for wrong in ({"digest": "d" * 39}, {"revision": "v1"}, {"digest": "D" * 64}):
        with pytest.raises(pydantic.ValidationError):
            SuitePin.model_validate({**pins[0], **wrong})
