"""A sandbox root for scripts/ops/backup_drill.sh: a copy of the script, a fake curl on
PATH and fake dev/backup_loom.py and dev/restore_loom.py, so its ClickHouse stages run
without a server. The unit and the Postgres integration tests share it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLES = "namespaces memory memory_embeddings documents chunks shared erasure_requests agent_events audit_log idempotency".split()

FAKE_CURL = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$DRILL_ARGV"
cat >>"$DRILL_STDIN"
case "$*" in
  *version*) echo 26.8 ;;
  *'system.parts'*) echo "${DRILL_MERGED:-0}" ;;
  *'FROM system.tables'*) printf '%s\n' $DRILL_SERVER_TABLES ;;
  *'count() FROM `loom_drill`'*) echo "${DRILL_RESTORED:-2}" ;;
  *) echo 2 ;;
esac
"""

FAKE_BACKUP = """
import json, os, sys
out = sys.argv[sys.argv.index("--out-dir") + 1]
tables = os.environ["DRILL_TABLES"].split()
bad = os.environ.get("DRILL_FAIL", "")
for t in tables:
    open(os.path.join(out, t + ".jsonl"), "w").write("{}\\n{}\\n")
rows = [{"name": t, "rows": 2, **({"error": "boom"} if t == bad else {})} for t in tables]
complete = os.environ.get("DRILL_COMPLETE", "true") == "true"
json.dump({"complete": complete, "tables": rows}, open(os.path.join(out, "manifest.json"), "w"))
sys.exit(int(os.environ.get("DRILL_BACKUP_RC", "0")))
"""

FAKE_RESTORE = """
import os, sys
open(os.environ["DRILL_RESTORE_ARGV"], "w").write(" ".join(sys.argv[1:]))
sys.exit(int(os.environ.get("DRILL_RESTORE_RC", "0")))
"""

CLICKHOUSE_ENV = (
    "LOOM_CH_HOST=ch.example\nLOOM_CH_PORT=8443\nLOOM_CH_USER=u\n"
    "LOOM_CH_PASSWORD='s3cr\"et'\nLOOM_CH_DATABASE=loom\n"
)


def write_tool(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def make_sandbox(root: Path, env_file: str = CLICKHOUSE_ENV) -> Path:
    """`root` laid out as a repository with the drill, the fakes and `env_file` as .env."""
    (root / "scripts/ops").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/ops/backup_drill.sh", root / "scripts/ops/")
    (root / "dev").mkdir()
    (root / "dev/backup_loom.py").write_text(FAKE_BACKUP)
    (root / "dev/restore_loom.py").write_text(FAKE_RESTORE)
    (root / ".env").write_text(env_file)
    (root / "bin").mkdir()
    write_tool(root / "bin/curl", FAKE_CURL)
    return root


def drill_env(box: Path, path: str | None = None, **env: str) -> dict[str, str]:
    """The environment the sandbox's drill runs in: the sandbox's bin first on PATH,
    and none of the caller's own Postgres variables, so the drill reads only what
    `env` and .env give it."""
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "LOOM_PG_"))}
    return {
        **inherited,
        "PATH": f"{box / 'bin'}:{path if path is not None else os.environ['PATH']}",
        "PYTHON": sys.executable,
        "DRILL_ARGV": str(box / "argv"),
        "DRILL_STDIN": str(box / "stdin"),
        "DRILL_RESTORE_ARGV": str(box / "restore_argv"),
        "DRILL_TABLES": " ".join(TABLES),
        "DRILL_SERVER_TABLES": " ".join(TABLES),
        **env,
    }


def drill_argv(box: Path, *args: str) -> list[str]:
    return ["bash", str(box / "scripts/ops/backup_drill.sh"), *args]


def run_drill(
    box: Path, *args: str, path: str | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        drill_argv(box, *args),
        env=drill_env(box, path, **env),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
