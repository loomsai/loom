"""`make bench-raw-vs-extracted`: the cap on every paid line, the resume branches and the
fresh BEAM refusal, run against an interpreter that logs its arguments instead of running."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
URL = "http://bench-host:7777"
# Variables a developer's shell may set that the target reads; none may leak into a case.
_LEAKS = {"MAKEFLAGS", "MFLAGS", "MAKELEVEL", "PYTHONPATH", "MODEL", "ORG", "STAGE", "DRY"}
_LEAKS |= {"RESUME", "OUT", "MAX_SPEND_USD", "LOOM_BASE_URL"}
ENV = {k: v for k, v in os.environ.items() if k not in _LEAKS}


class Target:
    """The target in a temporary OUT, with a fake `python` that appends each call's
    arguments to a log and exits 0, or for a `stage-check` call CHECK_CODE (CHECK_500K on
    the BEAM 500K record)."""

    def __init__(self, tmp_path: Path) -> None:
        self.make = shutil.which("make") or pytest.skip("needs make")
        self.out = tmp_path / "out"
        self.log = tmp_path / "calls.log"
        self.fake = tmp_path / "python"
        self.fake.write_text(
            '#!/bin/sh\necho "$*" >> "$CALLS"\n'
            'case "$*" in *stage-check*beam-500k*) exit "$CHECK_500K" ;;\n'
            '  *stage-check*) exit "$CHECK_CODE" ;; esac\nexit 0\n'
        )
        self.fake.chmod(0o755)

    def touch(self, *names: str) -> None:
        for name in names:
            (self.out / name).parent.mkdir(parents=True, exist_ok=True)
            (self.out / name).write_text("{}")

    def run(
        self, *variables: str, check_code: int = 0, check_500k: int | None = None
    ) -> tuple[int, str, list[str]]:
        """(exit code, output, the fake's calls) of one make run. Make exits 2 whenever the
        recipe fails, and its last line names the recipe's own code (`Error 3`)."""
        check_500k = check_code if check_500k is None else check_500k
        self.log.unlink(missing_ok=True)
        done = subprocess.run(
            [self.make, "bench-raw-vs-extracted", f"PYTHON={self.fake}", f"OUT={self.out}"]
            + [f"LOOM_BASE_URL={URL}", *variables],
            cwd=ROOT,
            env={
                **ENV,
                "CALLS": str(self.log),
                "CHECK_CODE": str(check_code),
                "CHECK_500K": str(check_500k),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return done.returncode, done.stdout + done.stderr, calls


def _recipe() -> str:
    text = (ROOT / "Makefile").read_text()
    return text.split("\nbench-raw-vs-extracted:\n", 1)[1].split("\n\n", 1)[0]


def test_make_target_passes_cap_to_every_stage(tmp_path: Path) -> None:
    # Every paid harness line in the recipe, resumes included, carries the cap.
    paid = re.findall(r"\$\(RVE_(?:LME|BEAM)\)[^;&]*", _recipe())
    assert len(paid) == 7 and all("$(RVE_CAP)" in line for line in paid)
    t = Target(tmp_path)

    code, _, calls = t.run("STAGE=pilot", "MAX_SPEND_USD=500")
    assert code == 0 and len(calls) == 1
    assert f"--plan {t.out}/plan-pilot.json --transcripts 10 --max-spend-usd 500" in calls[0]
    assert f"--base-url {URL}" in calls[0]
    # The paid line takes the model and the org from the plan unless they are set.
    assert "--model" not in calls[0] and "--org" not in calls[0]
    _, _, calls = t.run("STAGE=pilot", "MODEL=claude-x", "ORG=acme")
    assert "--model claude-x --org acme" in calls[0] and "--max-spend-usd" not in calls[0]

    code, _, calls = t.run("STAGE=beam", "MAX_SPEND_USD=3200")
    assert code == 0 and calls[0].endswith(f"stage-check {t.out}/lme/record.json")
    # 500K, the check of its record, then 100K under the same cap.
    assert calls[2].endswith(f"stage-check {t.out}/beam-500k/record.json")
    assert [c.count("--max-spend-usd 3200") for c in calls[1:]] == [1, 0, 1]
    _, _, calls = t.run("STAGE=beam")
    assert not any("--max-spend-usd" in c for c in calls)
    assert f"--spent-before {t.out}/beam-500k/record.json --out {t.out}/beam-100k" in calls[3]
    assert all(f"--data-dir {t.out}/beam-data" in c for c in (calls[1], calls[3]))
    # The 500K harness exits 0 on a record that is not healthy: 100K does not start.
    code, output, calls = t.run("STAGE=beam", check_500k=3)
    assert code == 2 and len(calls) == 3 and "Error 3" in output
    assert f"--plan {t.out}/plan-beam-500k.json" in calls[1]
    assert output.startswith("stage beam: the 500K run did not end healthy, so 100K does not")

    code, _, calls = t.run("DRY=1")
    assert code == 0 and len(calls) == 4
    for call in calls:
        assert all(
            f in call for f in ("--dry", "--plan-out", "--model", "--org", f"--base-url {URL}")
        )
    for variables in (["MAX_SPEND_USD=10"], ["RESUME=1"]):
        code, output, calls = t.run("DRY=1", *variables)
        assert code == 2 and calls == [] and output.startswith("MAX_SPEND_USD and RESUME apply")
    code, output, calls = t.run()
    assert code == 2 and calls == [] and output.startswith("set STAGE=pilot|lme|beam")
    code, _, calls = t.run("STAGE=lme", "MAX_SPEND_USD=400")
    assert code == 0 and calls[0].endswith(f"stage-check {t.out}/pilot/record.json")
    assert f"--plan {t.out}/plan-lme.json --max-spend-usd 400" in calls[1]
    code, output, calls = t.run("STAGE=lme", check_code=3)
    assert code == 2 and len(calls) == 1 and output.startswith("stage lme refused")
    assert "Error 3" in output


def test_make_target_resume_branches(tmp_path: Path) -> None:
    t = Target(tmp_path)
    for stage in ("pilot", "lme"):
        code, _, calls = t.run(f"STAGE={stage}", "RESUME=1", "MAX_SPEND_USD=90")
        assert code == 0 and len(calls) == 1
        assert f"--resume {t.out}/{stage} --max-spend-usd 90" in calls[0]
        assert "--plan" not in calls[0]

    # No 500K record: resume 500K, check its record, then start 100K.
    code, _, calls = t.run("STAGE=beam", "RESUME=1")
    assert code == 0 and len(calls) == 3
    assert f"--resume {t.out}/beam-500k" in calls[0]
    assert calls[1].endswith(f"stage-check {t.out}/beam-500k/record.json")
    assert f"--plan {t.out}/plan-beam-100k.json" in calls[2]
    # The resumed 500K run ends on a record that is not healthy: 100K does not start.
    code, output, calls = t.run("STAGE=beam", "RESUME=1", check_code=3)
    assert code == 2 and len(calls) == 2 and "Error 3" in output
    assert output.startswith("stage beam: the 500K run did not end healthy, so 100K does not")
    # A healthy 500K record and no 100K run: the 500K check, then 100K starts.
    t.touch("beam-500k/record.json")
    code, _, calls = t.run("STAGE=beam", "RESUME=1")
    assert code == 0 and calls[0].endswith(f"stage-check {t.out}/beam-500k/record.json")
    assert f"--plan {t.out}/plan-beam-100k.json" in calls[1]
    # An unhealthy 500K record: 100K does not start.
    code, output, calls = t.run("STAGE=beam", "RESUME=1", check_code=3)
    assert code == 2 and len(calls) == 1 and "Error 3" in output
    assert output.startswith("stage beam: the 500K run did not end healthy, so 100K does not")
    # A 100K run that started: resume it.
    t.touch("beam-100k/run.json")
    code, _, calls = t.run("STAGE=beam", "RESUME=1")
    assert code == 0 and len(calls) == 1 and f"--resume {t.out}/beam-100k" in calls[0]
    # Both records: nothing to resume.
    t.touch("beam-100k/record.json")
    code, output, calls = t.run("STAGE=beam", "RESUME=1")
    assert code == 2 and calls == []
    assert output.startswith("stage beam: both BEAM runs wrote their records; nothing to resume")


def test_fresh_beam_after_500k_names_resume(tmp_path: Path) -> None:
    t = Target(tmp_path)
    t.touch("lme/record.json", "beam-500k/record.json")
    resume = f"STAGE=beam RESUME=1 OUT={t.out} LOOM_BASE_URL={URL}"
    for started in (False, True):
        if started:
            t.touch("beam-100k/run.json")
        code, output, calls = t.run("STAGE=beam")
        assert code == 2 and calls == [f"-m bench.raw_sessions stage-check {t.out}/lme/record.json"]
        assert output.startswith("stage beam: the 500K run finished")
        assert f"{resume}; to run both" in output and "MAX_SPEND_USD" not in output
        _, output, _ = t.run("STAGE=beam", "MAX_SPEND_USD=3200")
        assert f"{resume} MAX_SPEND_USD=3200; to run both" in output
    # With both records the 500K harness runs, and its own folder check refuses it.
    t.touch("beam-100k/record.json")
    _, _, calls = t.run("STAGE=beam")
    assert f"--plan {t.out}/plan-beam-500k.json" in calls[1]
