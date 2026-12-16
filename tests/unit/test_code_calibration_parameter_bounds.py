"""`code.calibrate` at its supported maximum: every read fits one HTTP form field.

`code_calibrate_probes` is bounded at 1,000, and `_namespace_probes` asks the store
for five documented functions per probe. At the ceiling that is 5,000 symbol ids.
Bound as one `{ids:Array(String)}` parameter they would be 5,000 x 36 bytes ≈
180,000 bytes in a single form field, over ClickHouse's default
`http_max_field_value_size` of 128 KiB, which the server refuses with "Field value
too long".

The fake below refuses a bound parameter the way the server does, and answers the
documented-symbol, unit and pool reads from one fixture.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from annotated_types import Le
from clickhouse_connect.driver.binding import format_bind_value

from server.code.store.index import CodeRepo
from server.settings.catalog import CodeSettings

_HTTP_FIELD_BYTES = 128 * 1024
# The setting's ceiling, and the five documented functions `_namespace_probes` reads a probe.
_MAX_PROBES = next(
    bound.le
    for bound in CodeSettings.model_fields["code_calibrate_probes"].metadata
    if isinstance(bound, Le)
)
_DOCUMENTED = _MAX_PROBES * 5


class _BoundedCH:
    """ClickHouse's HTTP field limit, and the three reads `code.calibrate` makes."""

    def __init__(self, documented: int) -> None:
        self.symbols = [
            (f"{i:032x}", f"Return the total weight of bucket {i} now.") for i in range(documented)
        ]
        # A draw order the server's `cityHash64(chunk_id)` would give: fixed, and not
        # the id order, so a merge that keeps chunk order instead of the hash fails.
        self.draw = {s: (i * 7919) % documented for i, (s, _) in enumerate(self.symbols)}
        self.paths = {s: f"src/d{i % 4}/m{i}.py" for i, (s, _) in enumerate(self.symbols)}
        self.docs = dict(self.symbols)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            assert size <= _HTTP_FIELD_BYTES, (
                f"param {name} is {size} bytes, over ClickHouse's "
                f"{_HTTP_FIELD_BYTES}-byte http_max_field_value_size"
            )
        if "FROM loom.code_symbols" in sql:
            rows = self.symbols[: params["limit"]]
            return [{"symbol_id": s, "name": "weight", "doc": d} for s, d in rows]
        if "symbol_ids[1] IN" in sql:
            rows = [
                {
                    "path": self.paths[s],
                    "context_text": f"{self.paths[s]} · src/d · symbol {s}",
                    "symbol_id": s,
                    "draw": self.draw[s],
                }
                for s in params["ids"]
            ]
            return rows  # in id order: the merge sorts on the draw
        assert "context_text" in sql  # the pool read
        return [
            {"path": self.paths[s], "context_text": f"{self.paths[s]} · src/d · symbol {s}"}
            for s, _ in self.symbols[: params["limit"]]
        ]


@pytest.mark.asyncio
async def test_calibration_units_at_the_supported_maximum_fit_one_form_field() -> None:
    ch = _BoundedCH(_DOCUMENTED)
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    units = await repo.calibration_units("org", "ns", "m", limit=_DOCUMENTED)
    pool = await repo.calibration_pool("org", "ns", "m", limit=_DOCUMENTED)

    # Every documented symbol was read, in the draw order the merge must preserve.
    text_of = {s: f"{ch.paths[s]} · src/d · symbol {s}" for s, _ in ch.symbols}
    symbol_of = {text: s for s, text in text_of.items()}
    assert len(units) == _DOCUMENTED
    assert len(pool) == _DOCUMENTED
    assert [ch.draw[symbol_of[u["context_text"]]] for u in units] == sorted(ch.draw.values())
    assert [u["doc"] for u in units] == [ch.docs[symbol_of[u["context_text"]]] for u in units]


@pytest.mark.asyncio
async def test_namespace_probes_at_the_supported_maximum_are_read_and_sampled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import admin
    from server.core import ch as ch_module
    from server.embedding import embedder as embedder_module
    from server.settings import settings

    ch = _BoundedCH(_DOCUMENTED)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(
        embedder_module, "get_embedder", lambda: SimpleNamespace(model_name="probe-test-embedder")
    )
    monkeypatch.setattr(settings, "code_calibrate_probes", _MAX_PROBES)

    probes = await admin._namespace_probes("org", "ns")

    assert (len(probes.positives), len(probes.distractors)) == (_MAX_PROBES, _MAX_PROBES)
