"""`make server` hands uvicorn the trusted proxies the server's own settings resolve, so
uvicorn and the single-user check (`server.auth.single_user`) read one value."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _trusted(tmp_path: Path, env_file: str, **env: str) -> str:
    """The `--forwarded-allow-ips` `make server` starts uvicorn with, from a stub
    uvicorn on PATH; `python` runs the real settings resolver."""
    make = shutil.which("make") or pytest.skip("needs make")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "uvicorn").write_text('#!/bin/sh\necho "$@"\n')
    for stub in ("python", "uvicorn"):
        (bin_dir / stub).chmod(0o755)
    (tmp_path / "loom.env").write_text(env_file)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    done = subprocess.run(
        [make, "-s", "server"],
        cwd=ROOT,
        env={
            **clean,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOOM_ENV_FILE": str(tmp_path / "loom.env"),
            "LOOM_SETTINGS_FILE": "",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    args = done.stdout.split()
    return args[args.index("--forwarded-allow-ips") + 1]


def test_proxies_named_only_in_the_env_file_reach_uvicorn(tmp_path: Path) -> None:
    assert _trusted(tmp_path, "LOOM_TRUSTED_PROXIES=::1\n") == "::1"


def test_the_environment_wins_over_the_env_file(tmp_path: Path) -> None:
    proxies = _trusted(tmp_path, "LOOM_TRUSTED_PROXIES=::1\n", LOOM_TRUSTED_PROXIES="10.0.0.0/8")
    assert proxies == "10.0.0.0/8"


def test_set_nowhere_uvicorn_trusts_loopback(tmp_path: Path) -> None:
    assert _trusted(tmp_path, "") == "127.0.0.1"
