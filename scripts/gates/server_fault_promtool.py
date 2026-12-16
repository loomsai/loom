"""Run the server-fault SLO expression docs/operations/monitoring.md states under
`promtool test rules`, so the page and what Prometheus evaluates cannot drift.

    python -m scripts.gates.server_fault_promtool

Needs promtool on PATH and PyYAML."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

PAGE = Path(__file__).resolve().parents[2] / "docs" / "operations" / "monitoring.md"
RECORD = "loom:server_fault_ratio:10m"


def expression(page: Path) -> str:
    """The fenced promql block under the page's server-fault heading."""
    text = page.read_text(encoding="utf-8")
    section = text.split("### Server-fault SLO", 1)[1]
    match = re.search(r"```promql\n(.*?)```", section, re.S)
    if match is None:
        raise SystemExit(f"{page}: no promql block under 'Server-fault SLO'")
    return match.group(1).strip()


def _requests(status: str, per_min: int, op: str = "memory.set") -> dict[str, str]:
    labels = f'loom_operation="{op}",loom_transport="http",loom_slo_class="write"'
    return {
        "series": f'loom_requests_total{{{labels},loom_status_class="{status}"}}',
        "values": f"0+{per_min}x20",
    }


def _auth(reason: str, surface: str, per_min: int) -> dict[str, str]:
    labels = f'reason="{reason}",loom_transport="http",loom_surface="{surface}"'
    return {"series": f"loom_auth_refusals_total{{{labels}}}", "values": f"0+{per_min}x20"}


def _process(code: str, surface: str, per_min: int) -> dict[str, str]:
    labels = f'loom_error_code="{code}",loom_transport="http",loom_surface="{surface}"'
    return {"series": f"loom_process_refusals_total{{{labels}}}", "values": f"0+{per_min}x20"}


# The build before this one: success and a namespace on loom.requests, no status class,
# and refusals without a surface.
_N_MINUS_1 = [
    {
        "series": 'loom_requests_total{loom_operation="memory.set",loom_namespace="shop",'
        'loom_transport="http",success="false",loom_error_code="INTERNAL_ERROR"}',
        "values": "0+50x20",
    },
    {
        "series": 'loom_auth_refusals_total{reason="unavailable",loom_transport="http"}',
        "values": "0+9x20",
    },
]

CASES: list[tuple[str, list[dict[str, str]], float]] = [
    ("ok and server requests", [_requests("ok", 3), _requests("server", 1)], 0.25),
    ("client refusals are no fault", [_requests("ok", 2), _requests("client", 2)], 0.0),
    ("every request refused by an unloaded revocation list", [_auth("unavailable", "op", 5)], 1),
    ("a cell-gated process", [_process("AUTH_UNAVAILABLE", "op", 4)], 1),
    ("a drifted process", [_requests("ok", 1), _process("CONFIG_DRIFT", "op", 1)], 0.5),
    (
        "a stopping process alone is no fault",
        [_requests("ok", 3), _process("PROCESS_STOPPING", "op", 6)],
        0.0,
    ),
    (
        "the caller's refusals and other surfaces are left out",
        [
            _requests("ok", 3),
            _requests("server", 1),
            _auth("expired", "op", 7),
            _auth("unavailable", "other", 7),
            _process("CONFIG_DRIFT", "other", 7),
        ],
        0.25,
    ),
    (
        "build N-1 beside N reads N's ratio",
        [_requests("ok", 3), _requests("server", 1), *_N_MINUS_1],
        0.25,
    ),
]


def rule_tests(rules: str) -> dict[str, Any]:
    return {
        "rule_files": [rules],
        "evaluation_interval": "1m",
        "tests": [
            {
                "name": name,
                "interval": "1m",
                "input_series": series,
                "promql_expr_test": [
                    {
                        "expr": RECORD,
                        "eval_time": "15m",
                        "exp_samples": [{"labels": RECORD, "value": value}],
                    }
                ],
            }
            for name, series, value in CASES
        ],
    }


def main() -> int:
    rules = {
        "groups": [{"name": "loom-slo", "rules": [{"record": RECORD, "expr": expression(PAGE)}]}]
    }
    with tempfile.TemporaryDirectory() as tmp:
        rules_path = Path(tmp, "rules.yaml")
        rules_path.write_text(yaml.safe_dump(rules), encoding="utf-8")
        tests_path = Path(tmp, "tests.yaml")
        tests_path.write_text(yaml.safe_dump(rule_tests(rules_path.name)), encoding="utf-8")
        run = subprocess.run(
            ["promtool", "test", "rules", tests_path.name],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=60,
        )
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    return run.returncode


if __name__ == "__main__":
    raise SystemExit(main())
