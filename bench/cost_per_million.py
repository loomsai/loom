"""Cost per million memories a month at list prices: the "Cost per million memories" part
of docs/benchmarks/results.md#memory-at-scale.

Reads the measured runs in bench/results/scale_memory.json and the prices and the priced
cell in bench/results/cost_prices.json, and prints two Markdown tables, each after a
sentence that states the prices file's inputs it takes:

- each memory op's ClickHouse CPU a call, measured on 20,000 keys in one namespace,
  priced a million calls at busy CPU and fixed for peak;
- each line of a Postgres-mode cell's monthly bill a million memories, fixed for peak,
  at the low and the high end of its inputs.

Model token prices are the server's price table's, for the models
bench/results/models.json names. Nothing is called: no store, server or provider.

    PYTHONPATH=$PWD .venv/bin/python bench/cost_per_million.py
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from server.observability.cost_accumulator import PRICE_PER_1K_TOKENS

RESULTS = Path(__file__).resolve().parent / "results"
SCALE = RESULTS / "scale_memory.json"
PRICES = RESULTS / "cost_prices.json"
MODELS = RESULTS / "models.json"

# The runs that metered ClickHouse CPU a call, one under each authority.
POSTGRES_RUN = "cost_20k_postgres"
CLICKHOUSE_RUN = "cost_20k_clickhouse"
# The run whose table sizes price storage: 250,000 keys under the Postgres authority.
SIZE_RUN = "single_250k_postgres"
CLICKHOUSE_TABLES = ("memory", "memory_versions", "memory_embeddings")
# Reads take both runs. Writes take the ClickHouse run alone: under Postgres a write's
# inserts are sent by the publication batch, whose statements carry no op.
UNIT_OPS = (
    ("memory.get", "`memory.get`", (POSTGRES_RUN, CLICKHOUSE_RUN)),
    ("memory.set", "`memory.set`", (CLICKHOUSE_RUN,)),
    ("memory.search", "`memory.search`", (POSTGRES_RUN, CLICKHOUSE_RUN)),
    ("memory.bulk_set", "`memory.bulk_set`, 20 entries", (CLICKHOUSE_RUN,)),
)
GIB = 2**30
# A ClickHouse Cloud compute unit's vCPU, what its unit-hour price buys.
VCPU_A_UNIT = 2

Json = dict[str, Any]


class Line(NamedTuple):
    """A line of the bill: its name, its basis and its dollars at the low and the high end."""

    name: str
    basis: str
    low: float
    high: float


def _cpu_ms(scale: Json, run: str, op: str) -> float:
    return float(scale["runs"][run]["ops"][op]["clickhouse"]["clickhouse_cpu_ms_per_call"])


def _clickhouse_gb_a_million(scale: Json) -> float:
    """ClickHouse bytes a key of the 250k Postgres run's memory tables, as GB a million
    keys."""
    run = scale["runs"][SIZE_RUN]
    stored = sum(run["parts_after"][table]["bytes"] for table in CLICKHOUSE_TABLES)
    return float(stored / run["pg"]["memory_current"]["rows"] / 1000)


def _at(value: Any, end: int) -> float:
    """One end of an input: its [low, high] pair's, or its one value."""
    return float(value[end] if isinstance(value, list) else value)


def _number(value: float) -> str:
    return f"{value:,g}"


def _ms(value: float) -> str:
    return f"{round(value):,}"


def _two_figures(value: float) -> float:
    """The value rounded to two significant figures."""
    return float(f"{value:.2g}")


def _usd(value: float) -> str:
    """Dollars at two significant figures, as the measured CPU carries no more."""
    rounded = _two_figures(value)
    if rounded == 0:
        return "$0"
    places = max(1 - math.floor(math.log10(rounded)), 0)
    return f"${rounded:,.{places}f}"


def _span(value: Any, show: Callable[[float], str] = _number) -> str:
    """An input as the page shows it: one value, or its low and high end."""
    low, high = show(_at(value, 0)), show(_at(value, 1))
    return low if low == high else f"{low} to {high}"


def unit_basis(costs: Json) -> str:
    """The prices file's inputs to the unit costs."""
    cell = costs["cell"]
    unit_hour = costs["prices"]["clickhouse_unit_hour_usd"]
    peak, share = cell["peak_over_average"], cell["clickhouse_busy_share"]
    return (
        f"A ClickHouse unit-hour of {VCPU_A_UNIT} vCPU costs ${_number(unit_hour)}. Fixed for"
        f" peak provisions the CPU for a peak of {_number(peak)} times the average rate at"
        f" {share:.0%} busy, {_number(_two_figures(peak / share))} times the busy price."
    )


def unit_costs(scale: Json, costs: Json) -> list[tuple[str, str, str, str]]:
    """Each op's ClickHouse CPU a call and its price a million calls, at busy CPU and
    provisioned for the peak."""
    cell = costs["cell"]
    vcpu_second = costs["prices"]["clickhouse_unit_hour_usd"] / VCPU_A_UNIT / 3600
    peak = cell["peak_over_average"] / cell["clickhouse_busy_share"]
    rows = []
    for op, label, runs in UNIT_OPS:
        ms = sorted(_cpu_ms(scale, run, op) for run in runs)
        busy = [m / 1000 * 1e6 * vcpu_second for m in ms]
        rows.append(
            (
                label,
                _span([ms[0], ms[-1]], _ms),
                _span([busy[0], busy[-1]], _usd),
                _span([busy[0] * peak, busy[-1] * peak], _usd),
            )
        )
    return rows


def bill_basis(costs: Json) -> str:
    """The prices file's cell: its size, its traffic, its ClickHouse and its fill."""
    cell = costs["cell"]
    sets = cell["sets_a_memory_a_month"]
    searches = cell["searches_a_memory_a_month"]
    gets = cell["gets_a_memory_a_month"]
    a_day = cell["memories"] * (sets + searches + gets) / (cell["hours_a_month"] / 24)
    low_fill, high_fill = (_at(cell["fill"], end) for end in (0, 1))
    return (
        f"The cell holds {_number(cell['memories'] / 1e6)} million memories at"
        f" {_number(sets)} sets, {_number(searches)} searches and {_number(gets)} gets a"
        f" memory a month, {a_day / 1e6:,.0f} million requests a day. Its ClickHouse runs at"
        f" {cell['clickhouse_busy_share']:.0%} busy at {_number(cell['peak_over_average'])}"
        f" times the average rate, resized to each cell's own peak. The low end prices cells"
        f" at {low_fill:.0%} fill, the high end at {high_fill:.0%}."
    )


class _End(NamedTuple):
    """What every line reads at one end of the inputs."""

    # Which of each [low, high] input pair this end reads.
    end: int
    hours: float
    # Millions of memories in a full cell, and in one at this end's fill.
    full: float
    filled: float
    # ClickHouse: a vCPU-hour's price and the busy share it is provisioned at.
    vcpu_hour: float
    share: float


def _line(name: str, basis: str, ends: Sequence[_End], dollars: Callable[[_End], float]) -> Line:
    low, high = (dollars(e) for e in ends)
    return Line(name, basis, low, high)


def _clickhouse_compute(scale: Json, cell: Json, ends: Sequence[_End]) -> list[Line]:
    """ClickHouse CPU, provisioned at its busy share. A memory's calls are provisioned for
    the cell's peak. The publication passes and the scan headroom are a cell's whatever its
    traffic, so they divide by the memories at each end's fill; `compaction_vcpu` is a full
    cell's and grows with its memories."""
    sets = cell["sets_a_memory_a_month"]
    searches = cell["searches_a_memory_a_month"]
    gets = cell["gets_a_memory_a_month"]
    get_ms = _cpu_ms(scale, POSTGRES_RUN, "memory.get")
    set_ms = _cpu_ms(scale, POSTGRES_RUN, "memory.set")
    publication_ms = cell["publication_cpu_ms_a_set"]
    re_emit_ms = cell["entity_re_emit_cpu_ms_a_set"]
    peak = float(cell["peak_over_average"])
    passes, pass_vcpu = cell["publication_passes_a_second"], cell["publication_pass_vcpu"]
    threads = float(cell["scan_threads_above_peak"])
    scan_share = float(cell["scan_busy_share"])

    def search_ms(e: _End) -> float:
        return _at(cell["search_cpu_ms"], e.end)

    def dollars_for_calls(e: _End, per_memory: float, ms: float) -> float:
        busy_seconds = per_memory * 1e6 * ms / 1000
        return busy_seconds * peak / e.share * e.vcpu_hour / 3600

    def dollars_for_cell_vcpu(e: _End, vcpu: float, memories: float) -> float:
        return vcpu * e.vcpu_hour * e.hours / memories

    def headroom_vcpu(e: _End) -> float:
        # The scan threads may run above the cell's peak up to a higher busy share than the
        # peak's own, so the room the peak's provisioning leaves under that share counts
        # against them. Room that covers them all leaves nothing to buy, not a credit.
        ms_a_memory: float = (
            searches * search_ms(e) + gets * get_ms + sets * (set_ms + publication_ms + re_emit_ms)
        )
        peak_busy = ms_a_memory / 1000 * e.filled * 1e6 / (e.hours * 3600) * peak
        return max((peak_busy + threads) / scan_share - peak_busy / e.share, 0.0)

    return [
        _line(
            "ClickHouse, searches",
            f"{_number(searches)} a memory a month at {_span(cell['search_cpu_ms'])} ms",
            ends,
            lambda e: dollars_for_calls(e, searches, search_ms(e)),
        ),
        _line(
            "ClickHouse, gets",
            f"{_number(gets)} a memory a month at {_number(get_ms)} ms",
            ends,
            lambda e: dollars_for_calls(e, gets, get_ms),
        ),
        _line(
            "ClickHouse, a set's reads",
            f"{_number(sets)} a memory a month at {_number(set_ms)} ms",
            ends,
            lambda e: dollars_for_calls(e, sets, set_ms),
        ),
        _line(
            "ClickHouse, publication",
            f"{_number(publication_ms)} ms a set",
            ends,
            lambda e: dollars_for_calls(e, sets, publication_ms),
        ),
        _line(
            "ClickHouse, entity re-emit",
            f"{_number(re_emit_ms)} ms a set",
            ends,
            lambda e: dollars_for_calls(e, sets, re_emit_ms),
        ),
        _line(
            "ClickHouse, publication passes",
            f"{_number(passes)} passes a second a cell beyond those in the per-set figure,"
            f" {_number(pass_vcpu)} vCPU each",
            ends,
            lambda e: dollars_for_cell_vcpu(e, passes * pass_vcpu / e.share, e.filled),
        ),
        _line(
            "ClickHouse, erasure compaction",
            f"{_span(cell['compaction_vcpu'])} vCPU a cell",
            ends,
            lambda e: dollars_for_cell_vcpu(
                e, _at(cell["compaction_vcpu"], e.end) / e.share, e.full
            ),
        ),
        _line(
            "ClickHouse, headroom for scan slots",
            f"{_number(threads)} threads above the cell's peak at {scan_share:.0%} busy",
            ends,
            lambda e: dollars_for_cell_vcpu(e, headroom_vcpu(e), e.filled),
        ),
    ]


def _storage(scale: Json, prices: Json, cell: Json, ends: Sequence[_End]) -> list[Line]:
    """ClickHouse bytes and backups, and the Postgres instances, whose disk they carry.
    `compaction_backup_tb` is a full cell's and grows with its memories; the instances are a
    cell's whatever its fill."""
    gb = _clickhouse_gb_a_million(scale)
    backups = cell["clickhouse_backups"]
    compacted_tb = cell["compaction_backup_tb"]
    tb_month = prices["clickhouse_tb_month_usd"]
    stored = gb * (1 + backups) * tb_month / 1000
    instances, gib = cell["postgres_instances"], cell["postgres_instance_gib"]
    instance_hour = gib / 8 * prices["postgres_i8g_8gib_hour_usd"]
    return [
        Line(
            "ClickHouse storage and backups",
            f"{gb:.1f} GB a million memories, {_number(backups)} backups",
            stored,
            stored,
        ),
        _line(
            "ClickHouse storage, backups of compacted parts",
            f"{_number(compacted_tb)} TB a cell",
            ends,
            lambda e: compacted_tb * tb_month / e.full,
        ),
        _line(
            "Postgres",
            f"{_number(instances)} i8g instances of {_number(gib)} GiB of memory a cell",
            ends,
            lambda e: instances * instance_hour * e.hours / e.filled,
        ),
    ]


def _models(cell: Json, models: Json) -> list[Line]:
    """Model tokens at the server's price table, in dollars a million tokens."""
    sets = cell["sets_a_memory_a_month"]
    searches = cell["searches_a_memory_a_month"]
    embedder, llm = models["embedding_model"], models["llm_model"]
    embed_rate = PRICE_PER_1K_TOKENS[embedder][0] * 1000
    llm_in, llm_out = (rate * 1000 for rate in PRICE_PER_1K_TOKENS[llm])
    set_tokens, query_tokens = cell["embedding_tokens_a_set"], cell["embedding_tokens_a_query"]
    embeds = cell["embeds_a_search"]
    entity_in, entity_out = cell["entity_input_tokens_a_set"], cell["entity_output_tokens_a_set"]
    embedding = (sets * set_tokens + searches * embeds * query_tokens) * embed_rate
    extraction = sets * (entity_in * llm_in + entity_out * llm_out)
    return [
        Line(
            "Embeddings",
            f"{_number(set_tokens)} tokens a set; {_number(query_tokens)} a query,"
            f" {_number(embeds)} query embeds a search; `{embedder}`",
            embedding,
            embedding,
        ),
        Line(
            "Entity extraction",
            f"{_number(entity_in)} input and {_number(entity_out)} output tokens a set; `{llm}`",
            extraction,
            extraction,
        ),
    ]


def _loom(prices: Json, cell: Json, ends: Sequence[_End]) -> list[Line]:
    """Loom's own processes, nodes and volumes. `web_processes` is a full cell's and follows
    its traffic, each at the CPU its pod requests (`web_vcpu_a_process`); the nodes and
    volumes are a cell's whatever its fill."""
    vcpu, gib = cell["worker_vcpu"], cell["volume_gib"]
    web_vcpu = cell["web_vcpu_a_process"]
    return [
        _line(
            "Loom web",
            f"{_span(cell['web_processes'])} processes a cell at {_number(web_vcpu)} vCPU each",
            ends,
            lambda e: (
                _at(cell["web_processes"], e.end)
                * web_vcpu
                * prices["web_vcpu_hour_usd"]
                * e.hours
                / e.full
            ),
        ),
        _line(
            "Loom workers",
            f"{_number(vcpu)} vCPU of nodes a cell, general-purpose to memory-optimized",
            ends,
            lambda e: vcpu * _at(prices["worker_vcpu_hour_usd"], e.end) * e.hours / e.filled,
        ),
        _line(
            "Loom volumes",
            f"{_number(gib)} GiB a cell",
            ends,
            lambda e: gib * GIB / 1e9 * prices["volume_gb_month_usd"] / e.filled,
        ),
    ]


def bill(scale: Json, costs: Json, models: Json) -> list[Line]:
    """Every line of the bill in dollars a million memories a month, at the low and the high
    end of its inputs. A line a cell pays whatever its traffic divides by the memories the
    cell holds at that end's fill; the other lines grow with the memories or the traffic."""
    prices, cell = costs["prices"], costs["cell"]
    full = cell["memories"] / 1e6
    ends = [
        _End(
            end=end,
            hours=cell["hours_a_month"],
            full=full,
            filled=full * _at(cell["fill"], end),
            vcpu_hour=prices["clickhouse_unit_hour_usd"] / VCPU_A_UNIT,
            share=cell["clickhouse_busy_share"],
        )
        for end in (0, 1)
    ]
    return [
        *_clickhouse_compute(scale, cell, ends),
        *_storage(scale, prices, cell, ends),
        *_models(cell, models),
        *_loom(prices, cell, ends),
    ]


def render(scale: Json, costs: Json, models: Json) -> str:
    """The two tables as Markdown, each after the sentence that states its inputs."""
    lines = bill(scale, costs, models)
    low, high = sum(line.low for line in lines), sum(line.high for line in lines)
    return "\n".join(
        [
            unit_basis(costs),
            "",
            "| Op | ClickHouse CPU a call (ms) | A million calls, busy | A million calls,"
            " fixed for peak |",
            "| --- | ---: | ---: | ---: |",
            *("| " + " | ".join(row) + " |" for row in unit_costs(scale, costs)),
            "",
            bill_basis(costs),
            "",
            "| Line | Basis | Low | High |",
            "| --- | --- | ---: | ---: |",
            *(f"| {ln.name} | {ln.basis} | {ln.low:.2f} | {ln.high:.2f} |" for ln in lines),
            f"| **Total** | | **{low:.2f}** | **{high:.2f}** |",
        ]
    )


def _load(path: Path) -> Json:
    data: Json = json.loads(path.read_text(encoding="utf-8"))
    return data


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--scale", type=Path, default=SCALE, help="the measured runs")
    ap.add_argument("--prices", type=Path, default=PRICES, help="the prices and the cell")
    ap.add_argument("--models", type=Path, default=MODELS, help="the priced models")
    args = ap.parse_args(argv)
    print(render(_load(args.scale), _load(args.prices), _load(args.models)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
