"""bench/cost_per_million.py: the cost tables in docs/benchmarks/results.md, and the
sentences that state their inputs, are the ones the script prints for the committed runs
and prices, and each input moves the lines it prices and no other."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from bench.cost_per_million import MODELS, PRICES, SCALE, Line, _usd, bill, render, unit_basis
from server.observability import cost_accumulator

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs" / "benchmarks" / "results.md"


def _committed() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    scale, costs, models = (json.loads(path.read_text()) for path in (SCALE, PRICES, MODELS))
    return scale, costs, models


def _tables(text: str) -> list[list[tuple[str, ...]]]:
    """Each Markdown table of a text as its rows of cells, without padding or the
    separator row."""
    tables: list[list[tuple[str, ...]]] = []
    table: list[tuple[str, ...]] = []
    for line in [*text.splitlines(), ""]:
        line = line.strip()
        if not line.startswith("|"):
            if table:
                tables.append(table)
            table = []
            continue
        cells = tuple(cell.strip() for cell in line.strip("|").split("|"))
        if not all(set(cell) <= set("-: ") for cell in cells):
            table.append(cells)
    return tables


def _by_name(lines: list[Line]) -> dict[str, Line]:
    return {line.name: line for line in lines}


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_page_holds_what_the_script_prints() -> None:
    printed = render(*_committed())
    page = PAGE.read_text(encoding="utf-8")
    tables = _tables(printed)
    assert len(tables) == 2
    for table in tables:
        assert table in _tables(page), f"{table[0]}: print it with bench/cost_per_million.py"
    sentences = [block for block in printed.split("\n\n") if not block.startswith("|")]
    assert len(sentences) == 2
    for sentence in sentences:
        assert _flat(sentence) in _flat(page), f"{sentence}: print it with the script"


def test_a_dearer_clickhouse_raises_each_compute_line_by_its_price_and_no_other_line() -> None:
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["prices"]["clickhouse_unit_hour_usd"] *= 1.5
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    compute = [name for name in before if name.startswith("ClickHouse, ")]
    assert len(compute) == 8
    for name in compute:
        assert after[name].low == pytest.approx(1.5 * before[name].low), name
        assert after[name].high == pytest.approx(1.5 * before[name].high), name
    assert [after[name] for name in before if name not in compute] == [
        before[name] for name in before if name not in compute
    ]


def test_a_dearer_postgres_raises_only_the_postgres_line() -> None:
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["prices"]["postgres_i8g_8gib_hour_usd"] *= 2
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    changed = [name for name in before if before[name] != after[name]]
    assert changed == ["Postgres"]
    assert after["Postgres"].high == pytest.approx(2 * before["Postgres"].high)


def test_the_embedding_line_takes_the_server_price_of_the_named_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scale, costs, models = _committed()
    before = _by_name(bill(scale, costs, models))["Embeddings"]
    rate = cost_accumulator.PRICE_PER_1K_TOKENS[models["embedding_model"]]
    monkeypatch.setitem(
        cost_accumulator.PRICE_PER_1K_TOKENS, models["embedding_model"], (2 * rate[0], rate[1])
    )
    after = _by_name(bill(scale, costs, models))["Embeddings"]
    assert after.low == pytest.approx(2 * before.low)


def test_a_dearer_search_needs_less_headroom_above_its_larger_peak() -> None:
    # The headroom provisions the scan threads at their busy share above the cell's peak,
    # less the room the peak's own provisioning leaves, so a busier peak leaves more.
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["cell"]["search_cpu_ms"] = [ms * 1.2 for ms in costs["cell"]["search_cpu_ms"]]
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    assert after["ClickHouse, searches"].low > before["ClickHouse, searches"].low
    headroom = "ClickHouse, headroom for scan slots"
    assert after[headroom].low < before[headroom].low


def test_a_peak_that_covers_the_scan_threads_needs_no_headroom_and_earns_no_credit() -> None:
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["cell"]["search_cpu_ms"] = [ms * 6 for ms in costs["cell"]["search_cpu_ms"]]
    headroom = _by_name(bill(scale, dearer, models))["ClickHouse, headroom for scan slots"]
    assert (headroom.low, headroom.high) == (0, 0)


def test_a_lower_fill_raises_only_the_lines_a_cell_pays_whatever_its_traffic() -> None:
    scale, costs, models = _committed()
    emptier = copy.deepcopy(costs)
    low_fill, high_fill = costs["cell"]["fill"]
    emptier["cell"]["fill"] = [low_fill, high_fill / 2]
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, emptier, models))
    raised = {name for name in before if after[name].high > before[name].high}
    assert raised == {
        "ClickHouse, publication passes",
        "ClickHouse, headroom for scan slots",
        "Postgres",
        "Loom workers",
        "Loom volumes",
    }
    assert all(after[name].low == before[name].low for name in before)
    assert all(after[name].high == before[name].high for name in before if name not in raised)


@pytest.mark.parametrize(
    ("dollars", "printed"),
    [(0, "$0"), (0.224, "$0.22"), (0.996, "$1.0"), (9.96, "$10"), (73.4, "$73"), (1761, "$1,800")],
)
def test_a_unit_cost_prints_two_significant_figures(dollars: float, printed: str) -> None:
    assert _usd(dollars) == printed


def test_the_peak_over_the_busy_share_prints_two_significant_figures() -> None:
    _, costs, _ = _committed()
    busier = copy.deepcopy(costs)
    busier["cell"]["clickhouse_busy_share"] = 0.55
    assert "at 55% busy, 5.5 times the busy price." in unit_basis(busier)


def test_an_op_with_no_clickhouse_cpu_prints_a_zero_cost() -> None:
    scale, costs, models = _committed()
    free = copy.deepcopy(scale)
    get = free["runs"]["cost_20k_postgres"]["ops"]["memory.get"]["clickhouse"]
    get["clickhouse_cpu_ms_per_call"] = 0.0
    assert "| `memory.get` | 0 to 16 | $0 to $0.68 | $0 to $4.1 |" in render(free, costs, models)
