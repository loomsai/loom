"""A read-only Python runtime for Windows parsers. No permission changes to the
user's Python installation, virtual environment or data directory."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from loom_extractor import windows_job

assert sys.platform == "win32"

# Only parser dependencies. In particular no .pth files or packages from the server.
_MODULES = (
    "loom_extractor",
    "pypdf",
    "cryptography",
    "_cffi_backend",
    "cffi",
    "pycparser",
    "sqlglot",
    "pyarrow",
    "numpy",
    "typing_extensions",
    "tzdata",
)


def _copy(source: Path, dest: Path, private: Path | None) -> None:
    if private and (
        private.is_relative_to(source.resolve()) or source.resolve().is_relative_to(private)
    ):
        raise OSError(f"the parser runtime overlaps the private directory at {source}")
    if source.is_dir():
        shutil.copytree(
            source,
            dest,
            ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test", "tests"),
            symlinks=True,
        )
    else:
        shutil.copyfile(source, dest)


def _install(root: Path, private: Path | None) -> None:
    # Grant this start's AppContainer read and execute on an empty directory.
    sid = windows_job.container_sid(root.name)
    tool = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    subprocess.run(
        [tool, root, "/grant", f"*{sid}:(OI)(CI)RX"],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    base = Path(sys.base_prefix)
    for name in ("python.exe", "DLLs", "Lib"):
        _copy(base / name, root / name, private)
    for dll in base.glob("*.dll"):
        _copy(dll, root / dll.name, private)
    packages = root / "packages"
    packages.mkdir()
    for name in _MODULES:
        spec = importlib.util.find_spec(name)
        if not spec or not spec.origin:
            continue
        source = Path(spec.origin)
        if spec.submodule_search_locations:
            source = source.parent
        _copy(source, packages / source.name, private)
        libs = source.with_name(f"{name}.libs")
        if libs.is_dir():
            _copy(libs, packages / libs.name, private)
    (root / "python._pth").write_text(".\nLib\nDLLs\npackages\n", encoding="ascii")


def environment(root: Path) -> dict[str, str]:
    return {"SYSTEMROOT": os.environ["SYSTEMROOT"], **windows_job.profile_environment(root.name)}


def command(root: Path, limits: str) -> list[str]:
    # Start the helper directly. Killing a venv launcher would leave its child alive.
    return [
        str(Path(sys.base_prefix) / "python.exe"),
        "-I",
        "-B",
        "-S",
        windows_job.__file__,
        str(root),
        limits,
    ]


@contextmanager
def runtime(private_dir: str) -> Iterator[Path]:
    private = Path(private_dir).resolve() if private_dir else None
    with ExitStack() as stack:
        temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="loom-parser-"))
        root = Path(temp).resolve()
        if private and root.is_relative_to(private):
            raise OSError("the parser needs a temporary directory outside the private directory")
        stack.enter_context(windows_job.profile(root.name))
        _install(root, private)
        limits = json.dumps(
            {"memory_bytes": 1 << 30, "cpu_s": 30, "probe": True, "private_dir": private_dir}
        )
        probe = subprocess.run(
            command(root, limits),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=root,
            env=environment(root),
            timeout=60,
            check=False,
        )
        if probe.returncode or probe.stdout != b"confined":
            why = probe.stderr.decode(errors="replace").strip()
            raise OSError(f"AppContainer isolation check failed ({probe.returncode}): {why}")
        yield root
