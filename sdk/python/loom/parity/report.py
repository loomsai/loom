"""The parity replay's gates, verdict and report: one dict, written as JSON and Markdown.

The report holds addresses, baseline ids, counts and request ids; query text only with
`--show-queries`; document text never. An interrupted run's report is marked incomplete
and judges nothing, since a partial sample is not the sample asked for.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from loom._files import write_atomic
from loom.parity.identifiers import identifier_verdict
from loom.parity.measures import rounded
from loom.parity.thresholds import (
    DECOYS_MAX,
    IDENTIFIER_RECALL_MIN,
    LITERAL_CLASSES,
    LITERAL_OVERLAP_MIN,
    NOT_COMPARABLE_MAX,
    NOT_FOUND_MAX,
    REACH_LOSS_MAX,
    UNMAPPED_MAX,
)

if TYPE_CHECKING:
    from loom.parity.replay import ReplayResult

FORMAT: Final = "loom-parity-report/1"
JSON_NAME: Final = "parity-report.json"
MARKDOWN_NAME: Final = "parity-report.md"
_MEASURES: Final = ("recall", "overlap", "rbo")

Verdict = Literal["pass", "fail", "incomplete"]


@dataclass(frozen=True, slots=True)
class Gate:
    gate: str
    cell: str
    value: float
    threshold: float
    verdict: Literal["pass", "fail"]


def _at_most(gate: str, value: int, threshold: int) -> Gate:
    return Gate(gate, "all", value, threshold, "pass" if value <= threshold else "fail")


def gates(result: ReplayResult) -> list[Gate]:
    """Every gate the run is judged on, sorted by (gate, cell); none for an interrupted run.
    The identifier_recall and decoys rows come from `identifier_verdict`."""
    if not result.complete:
        return []
    ident = identifier_verdict(result.identifier_cases, gate_decoys=result.options.identifier_gate)
    rows = [
        Gate(
            "identifier_recall",
            c.cell,
            round(c.recall or 0.0, 4),
            IDENTIFIER_RECALL_MIN,
            "pass" if c.verdict == "pass" else "fail",
        )
        for c in ident.cells
        if c.verdict != "not_applicable"
    ]
    for (principal, cls), cell in result.phase2.items():
        overlap = cell["overlap"]
        if cls in LITERAL_CLASSES and overlap is not None:
            verdict: Literal["pass", "fail"] = "pass" if overlap >= LITERAL_OVERLAP_MIN else "fail"
            name = f"{principal}/{cls}"
            rows.append(
                Gate("literal_overlap", name, round(overlap, 4), LITERAL_OVERLAP_MIN, verdict)
            )
    phase1, phase2 = result.phase1.values(), result.phase2.values()
    rows.append(_at_most("unmapped", sum(c["unmapped"] for c in phase1), UNMAPPED_MAX))
    not_found = sum(c["missing"].get("not_found", 0) for c in phase1)
    rows.append(_at_most("not_found", not_found, NOT_FOUND_MAX))
    if result.inputs["reach_measured"]:
        lost = sum(len(a) for a in result.reach.values())
        rows.append(_at_most("reach_loss", lost, REACH_LOSS_MAX))
    not_comparable = sum(c["not_comparable"] for c in phase2)
    rows.append(_at_most("not_comparable", not_comparable, NOT_COMPARABLE_MAX))
    if ident.decoys_gated:
        rows.append(_at_most("decoys", ident.decoys, DECOYS_MAX))
    return sorted(rows, key=lambda g: (g.gate, g.cell))


def _verdict(complete: bool, rows: Iterable[Gate]) -> Verdict:
    if not complete:
        return "incomplete"
    return "fail" if any(g.verdict == "fail" for g in rows) else "pass"


def verdict(result: ReplayResult) -> Verdict:
    """fail when any gate fails; incomplete for an interrupted run."""
    return _verdict(result.complete, gates(result))


def _identifiers(result: ReplayResult) -> dict[str, list[dict[str, Any]]]:
    """Every miss and every decoy of the identifier cases, gated or not, in cell order; with
    --show-queries each names the identifier text."""
    texts = {q["query_id"]: q["identifiers"] for q in result.queries if "identifiers" in q}
    misses: list[dict[str, Any]] = []
    decoys: list[dict[str, Any]] = []
    for cell in sorted(result.identifier_cases):
        principal = cell.split("/", 1)[0]
        for case in result.identifier_cases[cell]:
            said = texts.get(case.query_id)
            row: dict[str, Any] = {"query_id": case.query_id, "principal": principal}
            for rank, address in case.misses:
                miss = {**row, "rank": rank, "address": address}
                if said is not None:
                    miss["identifier_text"] = ", ".join(said)
                misses.append(miss)
            for rank, address, index in case.decoys:
                decoy = {**row, "rank": rank, "address": address, "identifier": index}
                if said is not None:
                    decoy["identifier_text"] = said[index]
                decoys.append(decoy)
    return {"misses": misses, "decoys": decoys}


def as_dict(result: ReplayResult) -> dict[str, Any]:
    """The report: what `to_json` writes and `to_markdown` renders."""
    rows = gates(result)
    return {
        "format": FORMAT,
        "complete": result.complete,
        "phase": result.phase,
        "finished": result.finished,
        "inputs": result.inputs,
        "principals": result.principals,
        "phase1": [
            {"principal": p, "class": c, **cell} for (p, c), cell in sorted(result.phase1.items())
        ],
        "phase2": [
            {
                "principal": p,
                "class": c,
                **{k: rounded(v) if k in _MEASURES else v for k, v in cell.items()},
            }
            for (p, c), cell in sorted(result.phase2.items())
        ],
        "identifiers": _identifiers(result),
        "reach": [
            {"principal": p, "class": c, "lost": len(lost), "addresses": sorted(set(lost))}
            for (p, c), lost in sorted(result.reach.items())
        ],
        "queries": result.queries,
        "gates": [asdict(g) for g in rows],
        "verdict": _verdict(result.complete, rows),
    }


def to_json(result: ReplayResult) -> str:
    """The report as JSON: sorted keys and no clock, so the same inputs give the same bytes."""
    return json.dumps(as_dict(result), sort_keys=True, indent=2) + "\n"


def _cell(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in sorted(value.items())) or "-"
    if isinstance(value, list):
        return ", ".join(_cell(v) for v in value) or "-"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(title: str, rows: Sequence[dict[str, Any]], columns: dict[str, str]) -> list[str]:
    if not rows:
        return [f"## {title}", "", "None.", ""]
    lines = [f"## {title}", "", "| " + " | ".join(columns.values()) + " |"]
    lines.append("|" + " --- |" * len(columns))
    lines += ["| " + " | ".join(_cell(r.get(k)) for k in columns) + " |" for r in rows]
    return [*lines, ""]


def to_markdown(result: ReplayResult) -> str:
    """The report for a person, rendered from the same dict as `to_json`. Request ids are
    in the JSON only."""
    d = as_dict(result)
    i = d["inputs"]
    k = i["k"]
    stopped = (
        ""
        if d["complete"]
        else f", interrupted in phase {d['phase']} after {d['finished']} queries"
    )
    classes = ", ".join(i["classes"])
    lines = [
        f"# Parity replay: {d['verdict']}",
        "",
        f"{i['selected']} of {i['queries']} recorded queries at k = {k}{stopped}; classes "
        f"{classes}; recording sha256 {i['recording_sha256']}; map sha256 {i['map_sha256']}.",
        "",
    ]
    lines += _table("Principals", d["principals"], {"label": "Label", "token": "Token"})
    cell = {"principal": "Principal", "class": "Class"}
    lines += _table(
        "Phase 1: coverage",
        d["phase1"],
        {
            **cell,
            "hits": "Hits",
            "present": "Present",
            "missing": "Missing",
            "reasons": "Map reasons",
            "not_found_gaps": "Not found with a gap",
            "unmapped": "Unmapped",
            "deleted_upstream": "Deleted upstream",
            "map_stale": "Map stale",
        },
    )
    lines += _table(
        "Phase 2: retrieval",
        d["phase2"],
        {
            **cell,
            "queries": "Queries",
            "measured": "Measured",
            "not_comparable": "Not comparable",
            "not_readable": "Not readable",
            "recall": f"recall@{k}",
            "overlap": f"overlap@{k}",
            "rbo": "RBO",
            "unmapped_found_by_link": "Unmapped found by link",
            "gaps": "Gaps",
        },
    )
    query = {"query_id": "Query", "principal": "Principal", "rank": "Rank", "address": "Address"}
    lines += _table("Identifier misses", d["identifiers"]["misses"], query)
    lines += _table("Decoys", d["identifiers"]["decoys"], {**query, "identifier": "Identifier"})
    lines += _table("Reach", d["reach"], {**cell, "lost": "Lost", "addresses": "Addresses"})
    lines += _table(
        "Gates",
        d["gates"],
        {
            "gate": "Gate",
            "cell": "Cell",
            "value": "Value",
            "threshold": "Threshold",
            "verdict": "Verdict",
        },
    )
    return "\n".join(lines).rstrip("\n") + "\n"


def write(result: ReplayResult, out: Path) -> tuple[Path, Path]:
    """Write `parity-report.json` and `parity-report.md` into `out`, created if missing,
    each readable by its owner alone."""
    paths = out / JSON_NAME, out / MARKDOWN_NAME
    write_atomic(paths[0], to_json(result).encode(), mode=0o600)
    write_atomic(paths[1], to_markdown(result).encode(), mode=0o600)
    return paths
