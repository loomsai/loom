"""Whether the chdb-core release Loom Lite pins (lite/pyproject.toml) is on PyPI. Lite
installs from PyPI alone, so until that release is published no install of Lite can
resolve, and this says so once instead of each install failing on its own.

    python3 scripts/gates/lite_engine.py            # exit 1 when it is not published
    python3 scripts/gates/lite_engine.py --report   # a warning, exit 0, a PyPI outage too
    python3 scripts/gates/lite_engine.py --release  # a warning, exit 0; a PyPI outage exits 1

In a GitHub Actions step it also sets the step output `published`: true, false, or
unknown when PyPI did not answer. A release fails on unknown, since what waits on Lite
would be held with the run green; re-running its failed jobs asks again.
Standard library only: it runs before any environment is installed.
"""

from __future__ import annotations

import os
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

LITE_PYPROJECT = Path(__file__).resolve().parents[2] / "lite" / "pyproject.toml"
_PREFIX = "chdb-core=="


def pinned(pyproject: Path = LITE_PYPROJECT) -> str:
    """The chdb-core version Lite requires."""
    config = tomllib.loads(pyproject.read_text())["tool"]["hatch"]["metadata"]["hooks"]
    pins: list[str] = [r for r in config["custom"]["requires"] if r.startswith(_PREFIX)]
    if len(pins) != 1:
        raise SystemExit(f"{pyproject}: expected one {_PREFIX}<version> requirement")
    return pins[0].removeprefix(_PREFIX)


def published(version: str) -> bool:
    """Whether PyPI has chdb-core `version`; an answer other than 200 or 404 raises."""
    url = f"https://pypi.org/pypi/chdb-core/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=30):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def _output(state: str) -> None:
    """The step output `published` (`true`, `false`, or `unknown` when PyPI did not
    answer), in a GitHub Actions step."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as f:
            f.write(f"published={state}\n")


def main(argv: list[str]) -> int:
    release = "--release" in argv
    report = release or "--report" in argv
    version = pinned()
    try:
        found = published(version)
    except OSError as e:  # an outage, or an answer other than 200 or 404 (HTTPError)
        if not report:
            raise
        _output("unknown")
        level = "error" if release else "warning"
        print(
            f"::{level} title=PyPI did not answer::whether chdb-core {version} is on PyPI "
            f"is not known: {e}"
        )
        return 1 if release else 0
    _output(str(found).lower())
    if found:
        print(f"chdb-core {version} is on PyPI")
        return 0
    level = "warning" if report else "error"
    print(
        f"::{level} title=chdb-core {version} is not on PyPI::Loom Lite pins chdb-core "
        f"{version} (lite/pyproject.toml), which PyPI does not have yet, so no install of "
        "Lite can resolve: its smoke test and publication wait for that release"
    )
    return 0 if level == "warning" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
