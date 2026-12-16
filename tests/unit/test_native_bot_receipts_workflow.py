"""The storage part that runs a native bot test owes its receipt (`ci.yml`, job
`integration-postgres`, step `receipts`), which the step reads off the part's JUnit
report."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OWES_RECEIPT = "cell_bot_bootstrap_native=true"
OWES_PROOF = "cell_prepared_bot_native=true"


def _steps() -> list[dict]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    return workflow["jobs"]["integration-postgres"]["steps"]


def _script() -> str:
    return next(s for s in _steps() if s.get("id") == "receipts")["run"]


def _report(tmp_path: Path, modules: dict[str, str]) -> Path:
    """The JUnit report pytest writes for these modules of a `tests.integration` package."""
    package = tmp_path / "tree" / "tests" / "integration"
    package.mkdir(parents=True)
    for init in (package.parent / "__init__.py", package / "__init__.py"):
        init.write_text("")
    for name, source in modules.items():
        (package / f"{name}.py").write_text(source)
    report = tmp_path / "report.xml"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
            "tests/integration",
        ],
        cwd=package.parents[1],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert report.is_file()
    return report


def _owed(report: Path, tmp_path: Path, cwd: Path = ROOT) -> tuple[int, set[str]]:
    """The step's exit code and the outputs it wrote, run as GitHub runs it."""
    output = tmp_path / "github_output"
    output.write_text("")
    done = subprocess.run(
        ["bash", "-e", "-c", _script()],
        cwd=cwd,
        env={**os.environ, "REPORT": str(report), "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        timeout=20,
        check=False,
    )
    return done.returncode, set(output.read_text().split())


_BOOTSTRAP = {"test_cell_bot_bootstrap_native": "def test_a():\n    pass\n"}
_PROOF_IN_A_CLASS = {
    "test_cell_prepared_bot_native": "class TestProof:\n    def test_a(self):\n        pass\n"
}
_NEIGHBOUR = {"test_cell_bot_bootstrap_native_extra": "def test_a():\n    pass\n"}


@pytest.mark.parametrize(
    ("modules", "owed"),
    [
        (_BOOTSTRAP, {OWES_RECEIPT}),
        (_PROOF_IN_A_CLASS, {OWES_PROOF}),
        ({**_BOOTSTRAP, **_PROOF_IN_A_CLASS}, {OWES_RECEIPT, OWES_PROOF}),
        (_NEIGHBOUR, set()),
    ],
    ids=["module test", "class test", "both", "another module"],
)
def test_the_part_whose_report_names_a_native_bot_test_owes_its_receipt(
    tmp_path: Path, modules: dict[str, str], owed: set[str]
) -> None:
    assert _owed(_report(tmp_path, modules), tmp_path) == (0, owed)


def test_a_part_that_wrote_no_report_owes_no_receipt(tmp_path: Path) -> None:
    assert _owed(tmp_path / "missing.xml", tmp_path) == (0, set())


def test_a_native_bot_test_file_the_step_names_and_the_checkout_lacks_fails_it(
    tmp_path: Path,
) -> None:
    """A renamed test file fails the step instead of leaving its receipt unchecked."""
    code, owed = _owed(_report(tmp_path, _BOOTSTRAP), tmp_path, cwd=tmp_path)
    assert code != 0 and owed == set()


def test_each_owed_receipt_is_uploaded_from_the_variable_its_test_writes() -> None:
    """Fails when an upload's condition names an output the step does not write, or the
    upload reads another path than the variable the storage step gives the test: the
    receipt would then go unchecked with every part green."""
    steps = _steps()
    env = next(s for s in steps if s.get("id") == "storage_pytest")["env"]
    # The step reads the report the part's pytest wrote and uploaded; another name
    # would owe nothing.
    assert next(s for s in steps if s.get("id") == "receipts")["env"]["REPORT"] == env["REPORT"]
    [times] = [s for s in steps if s.get("name") == "Upload this part's test times"]
    assert times["with"]["path"] == env["REPORT"]
    receipts = {v for v in env if v.startswith("NATIVE_")}
    names = re.search(r"for name in ([\w ]+); do", _script())
    assert names
    written: set[str] = set()
    for name in names.group(1).split():
        source = (ROOT / f"tests/integration/test_{name}.py").read_text()
        [variable] = [v for v in receipts if v in source]
        [upload] = [
            s for s in steps if f"steps.receipts.outputs.{name} == 'true'" in s.get("if", "")
        ]
        assert upload["uses"].startswith("actions/upload-artifact@")
        assert upload["with"]["path"] == env[variable]
        assert upload["with"]["if-no-files-found"] == "error"
        written.add(variable)
    assert written == receipts
