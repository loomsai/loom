"""The transport refuses a time field an op cannot answer for, by name, before the
handler runs: an op that ignored it would answer about today."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.memory.app import past_time
from server.operations.registry import ALL_OPERATIONS
from server.transport import arg_check

K = "2030-01-01T00:00:00Z"


def _op(name: str) -> Any:
    return next(op for op in ALL_OPERATIONS if op.name == name)


def _fields(op: Any) -> set[str]:
    return set(getattr(op.input_model, "model_fields", {}))


def test_an_op_with_no_time_field_refuses_one_by_name() -> None:
    op = _op("context.pack")
    out = arg_check.past_time_refusal(op, {"org": "o", "task": "t", "known_as_of": K})
    assert out is not None
    assert out["code"] == "PAST_TIME_UNSUPPORTED" and out["unsupported_args"] == ["known_as_of"]
    assert "context.pack" in out["message"] and "known_as_of" in out["message"]
    assert arg_check.named_argument_error(op, {"org": "o", "task": "t", "as_of": K}) is not None


def test_a_null_time_field_is_not_a_time_field() -> None:
    op = _op("context.pack")
    assert arg_check.past_time_refusal(op, {"org": "o", "known_as_of": None}) is None
    assert arg_check.past_time_refusal(op, {"org": "o", "task": "t"}) is None


def test_an_op_that_has_the_field_is_not_refused() -> None:
    op = _op("memory.get")
    body = {"org": "o", "namespace": "n", "memory_key": "k", "known_as_of": K, "as_of": K}
    assert arg_check.past_time_refusal(op, body) is None


def test_the_three_point_reads_take_both_time_fields() -> None:
    for name in ("memory.get", "memory.get_by_id", "memory.bulk_get"):
        assert {"known_as_of", "as_of", "stated_dates_only"} <= _fields(_op(name)), name
    assert "version" in _fields(_op("memory.get"))


def test_every_op_without_a_time_field_refuses_it() -> None:
    """The guard reads the registry: an op added with no time field refuses one, and
    no op lets one through to a handler that would ignore it."""
    unguarded = []
    for op in ALL_OPERATIONS:
        config = getattr(op.input_model, "model_config", {})
        if config.get("extra") == "allow":
            continue  # a model that takes any field names its own
        for field in arg_check.PAST_TIME_FIELDS:
            refused = arg_check.past_time_refusal(op, {field: K})
            if (field in _fields(op)) == (refused is not None):
                unguarded.append((op.name, field))
    assert unguarded == []


def test_the_refusal_is_a_validation_error_with_its_own_code() -> None:
    assert issubclass(PastTimeUnsupportedError, ValidationError)
    assert PastTimeUnsupportedError.code == "PAST_TIME_UNSUPPORTED"
    assert PastTimeUnsupportedError("x").status_code == 422


def test_a_time_field_with_a_field_of_todays_read_is_refused() -> None:
    for extra in ("follow", "if_version", "include_recall_breakdown"):
        with pytest.raises(PastTimeUnsupportedError, match=extra):
            past_time.instants_of("memory.get", known_as_of=_at(), as_of=None, todays={extra: True})
        unset = past_time.instants_of(
            "memory.get", known_as_of=_at(), as_of=None, todays={extra: False}
        )
        assert unset is not None and unset.clock == "record"


def test_stated_dates_only_needs_a_time_field() -> None:
    with pytest.raises(ValidationError):
        past_time.instants_of("memory.get", known_as_of=None, as_of=None, stated_dates_only=True)
    assert past_time.instants_of("memory.get", known_as_of=None, as_of=None) is None


def _at() -> Any:
    from datetime import UTC, datetime, timedelta

    return datetime.now(UTC) - timedelta(hours=1)


def test_memory_get_takes_the_version_as_a_decimal_string() -> None:
    """A version stamp is epoch nanoseconds, above 2^53, which a JavaScript number
    rounds: the field takes the decimal string `version_text` carries, and its schema
    says so, so a generated client types it as a number or a string."""
    from pydantic import ValidationError

    from server.memory.api.models_crud import MemoryGetInput

    identity = {"org": "o", "namespace": "ns", "agent": "a", "memory_key": "k"}
    stamp = 1_796_545_707_000_000_001
    assert MemoryGetInput(**identity, version=str(stamp)).version == stamp
    assert MemoryGetInput(**identity, version=stamp).version == stamp
    assert MemoryGetInput(**identity).version is None
    kinds = {
        option.get("type")
        for option in MemoryGetInput.model_json_schema()["properties"]["version"]["anyOf"]
    }
    assert kinds == {"integer", "string", "null"}
    for bad in ("-1", "1e3", "12 ", "", str(2**64), -1):
        with pytest.raises(ValidationError):
            MemoryGetInput(**identity, version=bad)


@pytest.mark.parametrize(
    "fields",
    [{"known_as_of": "at"}, {"as_of": "at"}, {"as_of": "at", "stated_dates_only": True}],
)
async def test_search_trace_refuses_a_time_field(fields: dict[str, Any]) -> None:
    """memory.search_trace scores today's vectors. Its input is the search's, so the
    transport guard lets a time field through and the handler refuses it by name."""
    from server.memory.api.models_search import MemorySearchTraceInput
    from server.memory.app.search.trace import handle_memory_search_trace

    sent = {k: (_at() if v == "at" else v) for k, v in fields.items()}
    input = MemorySearchTraceInput(org="o", namespace="n", query="q", **sent)
    with pytest.raises(PastTimeUnsupportedError, match="memory.search_trace") as refused:
        await handle_memory_search_trace(input)
    for name in fields:
        assert name in str(refused.value)


def test_the_search_ops_take_both_time_fields() -> None:
    for name in ("memory.search", "memory.ask"):
        assert {"known_as_of", "as_of", "as_of_basis", "stated_dates_only"} <= _fields(_op(name))
    assert {"known_as_of", "as_of"} <= _fields(_op("search.query"))


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("namespace_scope", "all_mine"),
        ("namespace_scope", "taken_up"),
        ("page", "p-1"),
        ("legs", ["sessions"]),
        ("bodies", "unit"),
        ("bodies", "source"),
        ("entity_filter", ["Osaka"]),
        ("category", "ops"),
        ("quality_filter", True),
        ("min_similarity", 0.4),
        ("min_body_chars", 10),
        ("source_span_chars", 200),
    ],
)
def test_a_search_option_only_todays_state_answers_is_refused(option: str, value: Any) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import past_time as search_past_time

    base: dict[str, Any] = {"org": "o", "namespace": "n", "query": "q", "known_as_of": _at()}
    with pytest.raises(PastTimeUnsupportedError, match=option):
        search_past_time.asked("memory.search", MemorySearchInput(**{**base, option: value}))
    # The same option with no time field is a search of today's state.
    today = {k: v for k, v in base.items() if k != "known_as_of"}
    assert (
        search_past_time.asked("memory.search", MemorySearchInput(**{**today, option: value}))
        is None
    )
    # A soft category is a rank boost and is ignored, not refused.
    soft = MemorySearchInput(**base, category="ops", category_soft=True)
    assert search_past_time.asked("memory.search", soft) is not None
    # The shared copies are searched at another time as the private rows are.
    shared = MemorySearchInput(**base, scope="shared")
    assert search_past_time.asked("memory.search", shared) is not None


async def test_a_named_version_is_fenced_by_the_keys_lower_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of a named version judges its key by the versions at or below the one
    asked, as a read by key does. Fails when a key with a version a consolidation wrote
    below the asked one is served while a user's erasure is unfinished, when a version
    above the asked one hides a key, when a key that holds a full list of versions
    above the asked one is judged without the versions below it, when the versions are
    read in more than one statement a bound, or when a version asked below a full list
    loses its text to a second read that reached it first."""
    from datetime import UTC, datetime

    from server.memory.store import past_time as store
    from server.memory.store.rows import MemoryRow

    written = datetime(2030, 1, 1, tzinfo=UTC)
    low, asked, above = (1_900_000_000_000_000_000 + n for n in (1, 2, 3))
    # The newest version of a key that holds a full list of versions above `asked`.
    top = asked + store.VERSIONS_PER_KEY

    def row(key: str, version: int, tags: list[str], value: str = "") -> MemoryRow:
        return MemoryRow(
            memory_id=f"{key}-{version}",
            org="o",
            namespace="n",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=value,
            confidence=1.0,
            version=version,
            pinned=False,
            created_at=written,
            expires_at=None,
            tags=tags,
        )

    def key_id(key: str) -> store.KeyId:
        return ("a", "-", "-", key)

    history = {
        key_id("merged_below"): [
            row("merged_below", above, []),
            row("merged_below", asked, []),
            row("merged_below", low, ["consolidated"]),
        ],
        key_id("merged_above"): [
            row("merged_above", above, ["consolidated"]),
            row("merged_above", asked, []),
        ],
        key_id("long"): [
            *(row("long", version, []) for version in range(top, asked, -1)),
            row("long", asked, []),
            row("long", low, ["consolidated"]),
        ],
        key_id("long_kept"): [
            *(row("long_kept", version, []) for version in range(top, asked, -1)),
            row("long_kept", asked, []),
            row("long_kept", low, []),
        ],
    }
    # Each read of the versions at or below a bound: the versions named, and the bound.
    reads: list[tuple[list[Any], int]] = []

    async def versions_naming(
        org: str, namespace: str, named: Any, record_ns: int, **_: Any
    ) -> dict:
        reads.append((list(named), record_ns))
        whole = set(named)
        return {
            key: [
                row(key[3], r.version, r.tags, "the text") if (key, r.version) in whole else r
                for r in history[key]
                if r.version <= record_ns
            ][: store.VERSIONS_PER_KEY]
            for key in dict.fromkeys(key for key, _ in named)
        }

    async def bounds_and_heads(org: str, namespace: str, ids: Any, bound: int, **_: Any) -> Any:
        bounds = {
            key: store.KeyBounds(
                newest=history[key][0].version,
                last_delete=None,
                next_above=None,
                anonymized_through=None,
                high=False,
                first_write=written,
                newest_sha256="",
                newest_status="active",
            )
            for key in ids
        }
        heads = {key: store.Head(history[key][0].version, None, None, written) for key in ids}
        return bounds, heads, None

    async def fence_and_sizes(*_: Any) -> Any:
        return past_time.Fence(users=frozenset({"erased-user"})), {}

    async def refused(*_: Any) -> set:
        return set()

    monkeypatch.setattr(store, "versions_naming", versions_naming)
    monkeypatch.setattr(store, "bounds_and_heads", bounds_and_heads)
    monkeypatch.setattr(past_time, "_fence_and_sizes", fence_and_sizes)
    monkeypatch.setattr(past_time, "_refused", refused)
    monkeypatch.setattr(past_time, "request_scope", lambda: None)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", 0)

    below, over = (key_id("merged_below"), asked), (key_id("merged_above"), asked)
    # A later version of a key of the request puts the request's highest version above
    # the others: each key is still judged by its versions at or below its own.
    later = (key_id("merged_below"), above)
    # The newest version and an early one of a key with a full list between them.
    newest, early = (key_id("long"), top), (key_id("long"), asked)
    # Two versions below the newest of a full list, the higher asked first: the read
    # at the higher one reaches the lower one too.
    kept_top, kept_mid, kept_early = ((key_id("long_kept"), v) for v in (top, asked + 5, asked))
    kept = [kept_top, kept_mid, kept_early]
    targets = [below, over, later, *kept, newest, early]
    read = await past_time.read_versions("o", "n", targets, started_s=0, admitted=True)

    assert read.answers[below].found is False and read.answers[below].dropped is True
    served = read.answers[over].row
    assert served is not None and served.value == "the text"
    # The list of the key's newest versions ends above the early one, so the key is
    # read again at it and the consolidated version below it hides the key.
    assert read.answers[early].found is False and read.answers[early].dropped is True
    for target in kept:
        served = read.answers[target].row
        assert served is not None and served.value == "the text", target
    # One statement reads every key at the highest version asked, naming the versions
    # asked. A key with a full list is read again at each version asked below its
    # newest, with every version asked of it named again.
    assert reads == [(targets, top), (kept, asked + 5), ([*kept, newest, early], asked)]
