"""A search formats its query vector into parameter text once, and every statement that
binds it sends that text: the bytes clickhouse-connect would build from the list. A
parameter holding a string UTF-8 cannot encode is refused before the driver is called."""

from __future__ import annotations

import random
import struct
from datetime import UTC
from typing import Any

import pytest
from clickhouse_connect.driver import binding
from clickhouse_connect.driver.binding import bind_query, format_bind_value

import server.core.ch as ch_mod
from server.core.ch import QueryVector, driver_params
from server.core.errors import ValidationError
from server.embedding.bound import bounded_embed
from server.memory.app.retrieval import vector_search
from server.memory.domain.search_types import SearchQuery

DIM = 64
SQL = "SELECT cosineDistance(v, {q:Array(Float32)}) AS d FROM t WHERE org = {org:String}"


def _f32(x: float) -> float:
    return float(struct.unpack("f", struct.pack("f", x))[0])


def _vectors() -> list[list[float]]:
    rng = random.Random(7)
    draws = [
        lambda: rng.gauss(0.0, 0.05),
        lambda: _f32(rng.gauss(0.0, 0.05)),
        lambda: rng.uniform(-2.2250738585072014e-308, 2.2250738585072014e-308),  # denormal
        lambda: _f32(rng.uniform(-1.1754943508222875e-38, 1.1754943508222875e-38)),
        lambda: -0.0,
        lambda: rng.choice([5e-324, -5e-324, 1e300, -1e-300, 1.0, 0.1, 1 / 3]),
    ]
    out = [[rng.choice(draws)() for _ in range(3072)] for _ in range(20)]
    out.append([0.0, -0.0, 5e-324, -5e-324, _f32(1.4e-45), _f32(1e-40)])
    out.append([])
    return out


@pytest.mark.parametrize("vector", _vectors())
def test_the_text_is_the_drivers_own(vector: list[float]) -> None:
    qv = QueryVector(vector)
    assert qv == vector
    assert qv.param_text == format_bind_value(vector)
    sent = bind_query(SQL, driver_params({"q": qv, "org": "o"}), UTC)
    assert sent == bind_query(SQL, {"q": vector, "org": "o"}, UTC)


def test_other_parameters_pass_as_they_are() -> None:
    ids, vector = ["a"], [0.5]
    params = driver_params({"q": vector, "ids": ids})
    assert params["q"] is vector and params["ids"] is ids
    assert driver_params(None) == {}


_UNENCODABLE: dict[str, Any] = {
    "scalar": "k\ud800",
    "list item": ["a", "k\udfff"],
    "tuple member": [("n", "k\ud800")],
    "map key": {"k\ud800": "v"},
    "map value": {"k": "v\ud800"},
}


@pytest.mark.parametrize("value", _UNENCODABLE.values(), ids=list(_UNENCODABLE))
def test_a_parameter_utf8_cannot_encode_is_a_validation_error(value: Any) -> None:
    """Fails when such a parameter reaches the driver, or when the refusal's message
    carries the string it refuses."""
    with pytest.raises(ValidationError) as refused:
        driver_params({"org": "o", "key": value})
    assert refused.value.status_code == 422 and refused.value.code == "VALIDATION_FAILED"
    refused.value.message.encode("utf-8")
    assert "lone surrogate" in refused.value.message and refused.value.extra == {}


def test_parameters_utf8_can_carry_pass_as_the_same_objects() -> None:
    """Fails when the check copies, rewrites or refuses a value that encodes."""
    values: dict[str, Any] = {
        "accent": "clé",
        "cjk": "中文",
        "emoji": "\U0001f600",
        "nul": "a\x00b",
        "bytes": b"\xed\xa0\x80",
        "mixed": [1, 2.5, None],
        "empty": [],
        "pairs": [("n", "clé")],
        "map": {"k": "中文"},
    }
    sent = driver_params(values)
    assert sent.keys() == values.keys()
    assert all(sent[name] is value for name, value in values.items())


class _Result:
    column_names: tuple[str, ...] = ()
    column_types: tuple[Any, ...] = ()
    result_rows: list[tuple[Any, ...]] = []
    summary = None


class _Connection:
    """Binds each statement as clickhouse-connect does. It answers the lexical pool's
    ranking, which sends no vector, with one row, so the pool reads that row with the
    vector (`lexical_pool.rows_at`), and every other statement with no rows."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def query(self, sql: str, parameters: Any = None, **_: Any) -> _Result:
        self.sent.append(dict(parameters or {}))
        bind_query(sql, parameters or {}, UTC)
        result = _Result()
        if "ORDER BY lex_score DESC" in sql:
            result.column_names = ("agent", "user_id", "session_id", "memory_key", "lex_score")
            result.result_rows = [("a", "-", "-", "k", 1.0)]
        return result


class _Driver:
    """The server's async driver over one `_Connection`."""

    def __init__(self, conn: _Connection) -> None:
        self.conn = conn

    async def query(self, sql: str, parameters: Any = None, **_: Any) -> _Result:
        return self.conn.query(sql, parameters)


def _chdb_driver(conn: _Connection) -> Any:
    """Loom Lite's chDB client, running `conn`'s bind on its own threads."""
    from server.core import chdb

    client = chdb.AsyncChdbClient(size=2)
    client._client = lambda: conn  # type: ignore[method-assign]
    return client


class _Embedder:
    model_name = "m"

    async def embed(self, _text: str) -> list[float]:
        rng = random.Random(3)
        return [rng.gauss(0.0, 0.05) for _ in range(DIM)]


@pytest.mark.parametrize("make_driver", [_Driver, _chdb_driver], ids=["server", "chdb"])
async def test_one_search_pass_formats_its_vector_once(
    monkeypatch: pytest.MonkeyPatch, make_driver: Any
) -> None:
    from server.core import ch_schema_guard

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)

    driver_format = binding.format_bind_value
    formats = 0

    def counted(value: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal formats
        if isinstance(value, list) and len(value) == DIM:
            formats += 1
        return driver_format(value, *args, **kwargs)

    monkeypatch.setattr(binding, "format_bind_value", counted)

    vector = await bounded_embed(_Embedder(), "where does the user live")
    conn = _Connection()
    driver = make_driver(conn)
    client = ch_mod.CHClient()
    client._client = driver
    q = SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=vector,
        top_k=5,
        query_text="where does the user live",
        execution_planes=["fact", "chunk", "lexical"],
    )
    try:
        await vector_search(q, ch=client)
    finally:
        if hasattr(driver, "close"):
            await driver.close()

    texts = [str(p["q"]) for p in conn.sent if "q" in p]
    assert len(texts) >= 3, texts  # the fact, chunk and lexical statements
    assert formats == 0, f"the driver formatted the vector {formats} times"
    assert all(t is texts[0] for t in texts)
    assert texts[0] == driver_format(list(vector))


class _Stream:
    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


class _Recorder:
    """The driver under CHClient: records the method of each statement it is handed."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def query(self, sql: str, **_: Any) -> _Result:
        self.calls.append("query")
        return _Result()

    async def command(self, sql: str, **_: Any) -> None:
        self.calls.append("command")

    async def raw_query(self, sql: str, **_: Any) -> bytes:
        self.calls.append("raw_query")
        return b""

    async def raw_stream(self, sql: str, **_: Any) -> _Stream:
        self.calls.append("raw_stream")
        return _Stream()


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> tuple[ch_mod.CHClient, _Recorder, list[str]]:
    """A client over a recording driver, and the schema guard's reads of its ledger."""
    from server.core import ch_schema_guard

    guard_reads: list[str] = []

    async def nothing_pending(**_: Any) -> dict[str, str]:
        guard_reads.append("pending")
        return {}

    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    driver = _Recorder()
    client = ch_mod.CHClient()
    client._client = driver  # type: ignore[assignment]
    return client, driver, guard_reads


_READ = "SELECT value FROM loom.memory WHERE memory_key = {key:String}"
_LONE = {"key": "k\ud800"}


@pytest.mark.parametrize("method", ["query_one", "query_all", "query_columns", "raw_bytes"])
async def test_a_read_binding_a_lone_surrogate_is_refused_before_the_driver(
    recorded: tuple[ch_mod.CHClient, _Recorder, list[str]], method: str
) -> None:
    """Fails when the driver is handed the statement, or the refusal comes after the
    schema guard read its ledger."""
    client, driver, guard_reads = recorded
    with pytest.raises(ValidationError):
        await getattr(client, method)(_READ, _LONE)
    assert driver.calls == [] and guard_reads == []
    await getattr(client, method)(_READ, {"key": "clé"})
    assert len(driver.calls) == 1


async def test_a_stream_binding_a_lone_surrogate_is_refused_before_the_driver(
    recorded: tuple[ch_mod.CHClient, _Recorder, list[str]],
) -> None:
    """Fails when the stream is opened, or a refused one keeps a stream slot."""
    client, driver, guard_reads = recorded
    with pytest.raises(ValidationError):
        async with client.raw_stream(_READ, _LONE):
            pass
    assert driver.calls == [] and guard_reads == []
    async with client.raw_stream(_READ, {"key": "clé"}):
        pass
    assert driver.calls == ["raw_stream"]
    assert client._stream_slots._value == ch_mod.STREAM_SLOTS


async def test_a_command_binding_a_lone_surrogate_is_refused_before_the_driver(
    recorded: tuple[ch_mod.CHClient, _Recorder, list[str]],
) -> None:
    """Fails when the driver is handed a command whose parameter UTF-8 cannot encode, or
    a write is refused after the schema guard read its ledger."""
    client, driver, guard_reads = recorded
    delete = "ALTER TABLE loom.memory DELETE WHERE memory_key = {key:String}"
    with pytest.raises(ValidationError):
        await client.execute(delete, _LONE)
    assert driver.calls == []
    await client.execute(delete, {"key": "clé"})
    assert driver.calls == ["command"]
    # The schema guard reads its ledger for a write, not for an ALTER.
    update = "UPDATE loom.memory SET pinned = 1 WHERE memory_key = {key:String}"
    with pytest.raises(ValidationError):
        await client.execute(update, _LONE)
    assert driver.calls == ["command"] and guard_reads == []
    await client.execute(update, {"key": "clé"})
    assert driver.calls == ["command", "command"] and guard_reads == ["pending"]
