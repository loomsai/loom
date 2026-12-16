"""Every chart rule has a row in monitoring.md's alert tables that links its runbook, every
Watch row says why no chart rule reads its signal, and every alert of the dashboard specs is
a chart rule or a Watch row.

- An alert table is a monitoring.md table with an `Alert` or `Alert when` column. Its rows
  name chart rules only, and the runbooks they link are the chart's rules, one for one.
- Each row of the Watch table fills every cell, its reason included.
- Each `alert` block of a deploy/dashboards spec names a chart rule, or its name is a code
  span of a Watch row."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "deploy" / "helm" / "loom" / "rules"
MONITORING = "docs/operations/monitoring.md"
WATCH = "Watch"

NAME = re.compile(r"\bLoom[A-Z][A-Za-z0-9]*\b")
RUNBOOK_LINK = re.compile(r"\]\((?:[\w./-]*/)?alerts\.md#([a-z0-9]+)\)")
CODE_SPAN = re.compile(r"`([^`]+)`")
HEADING = re.compile(r"^(#+)\s+(.*)")
FENCE = re.compile(r"^\s*(```|~~~)")
SEPARATOR = re.compile(r"^\s*\|[\s:|-]+\|\s*$")


def chart_rules() -> set[str]:
    return {
        rule["alert"]
        for path in RULES.glob("*.rules.yaml")
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
        for rule in group["rules"]
        if "alert" in rule
    }


def cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def tables(text: str) -> list[tuple[str, list[str], list[str]]]:
    """Each table of a page outside code fences: the heading above it, its header cells
    and its body rows."""
    found: list[tuple[str, list[str], list[str]]] = []
    heading, table, fenced = "", None, False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced, table = not fenced, None
        elif fenced:
            continue
        elif heading_match := HEADING.match(line):
            heading, table = heading_match[2].strip(), None
        elif not line.lstrip().startswith("|"):
            table = None
        elif table is None:
            table = (heading, cells(line), [])
            found.append(table)
        elif not SEPARATOR.match(line):
            table[2].append(line)
    return found


def alert_rows(text: str) -> list[str]:
    return [
        row
        for _, header, rows in tables(text)
        if {"Alert", "Alert when"} & set(header)
        for row in rows
    ]


def watch_rows(text: str) -> list[str]:
    return [row for heading, _, rows in tables(text) if heading == WATCH for row in rows]


def dashboard_alerts(spec: object) -> list[dict]:
    """Each `alert` block of a dashboard spec."""
    if isinstance(spec, dict):
        alert = spec.get("alert")
        own = [alert] if isinstance(alert, dict) else []
        return own + [a for value in spec.values() for a in dashboard_alerts(value)]
    if isinstance(spec, list):
        return [a for value in spec for a in dashboard_alerts(value)]
    return []


def dashboard_problem(alert: dict, rules: set[str], watch: set[str]) -> str | None:
    """Why a dashboard alert block fails, or None. `watch` holds the Watch rows' code
    spans."""
    names = set(NAME.findall(json.dumps(alert)))
    if names - rules:
        return "not a rule: " + ", ".join(sorted(names - rules))
    name = alert.get("name")
    if names or (isinstance(name, str) and name in watch):
        return None
    return "names no rule and is no Watch row"


def _monitoring() -> str:
    return (ROOT / MONITORING).read_text(encoding="utf-8")


def test_every_chart_rule_has_an_alert_table_row_that_links_its_runbook() -> None:
    rules = chart_rules()
    rows = alert_rows(_monitoring())
    assert [row for row in rows if not NAME.findall(row) or set(NAME.findall(row)) - rules] == []
    linked = {anchor for row in rows for anchor in RUNBOOK_LINK.findall(row)}
    assert sorted({rule.lower() for rule in rules} ^ linked) == []


def test_every_watch_row_fills_every_cell() -> None:
    rows = watch_rows(_monitoring())
    assert rows
    assert [row for row in rows if not all(cells(row))] == []


def test_every_dashboard_alert_names_a_rule_or_a_watch_row() -> None:
    rules = chart_rules()
    watch = {span for row in watch_rows(_monitoring()) for span in CODE_SPAN.findall(row)}
    failing = []
    for path in sorted((ROOT / "deploy" / "dashboards").glob("*.json")):
        for alert in dashboard_alerts(json.loads(path.read_text(encoding="utf-8"))):
            if problem := dashboard_problem(alert, rules, watch):
                failing.append((path.name, alert.get("name"), problem))
    assert failing == []


PAGE = """\
# Monitoring

## What to alert on

| Signal | Alert when |
| --- | --- |
| `loom.x` | above 0 ([`LoomX`](alerts.md#loomx)) |

### Watch

| Signal | Watch for | Why no chart rule |
| --- | --- | --- |
| `loom.w` | above 0 (the board's `w drift` alert) | read on the board |
| `loom.v` | above 0 | |

## Operating

```text
| Signal | Alert when |
| --- | --- |
| `loom.u` | in a fence |
```
"""


def test_the_helpers_read_tables_and_dashboard_blocks() -> None:
    rules = {"LoomX"}
    assert alert_rows(PAGE) == ["| `loom.x` | above 0 ([`LoomX`](alerts.md#loomx)) |"]
    assert [cells(row)[0] for row in watch_rows(PAGE)] == ["`loom.w`", "`loom.v`"]
    assert [all(cells(row)) for row in watch_rows(PAGE)] == [True, False]
    watch = {span for row in watch_rows(PAGE) for span in CODE_SPAN.findall(row)}
    spec = {
        "tiles": [
            {"alert": {"name": "w drift"}},
            {"alert": {"name": "spike", "why": "LoomX at its defaults"}},
            {"alert": {"name": "w"}},
            {"alert": {"name": ""}},
            {"alert": {"why": "no name"}},
        ]
    }
    problems = [dashboard_problem(a, rules, watch) for a in dashboard_alerts(spec)]
    assert problems == [None, None] + ["names no rule and is no Watch row"] * 3
