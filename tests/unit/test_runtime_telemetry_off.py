"""ONNX Runtime's usage reporting is off in every Loom process on Linux and macOS: the
`server` package and the extractor's `loom_extractor.stt` package set the library's
switch as they are imported, every file that loads the library has the switch set by
then, and loading it after either package writes nothing under the home or the
temporary directory. The library's Windows build has no such reporter."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.unit.tracked_files import tracked

_REPO = Path(__file__).resolve().parents[2]
_SWITCH = "ORT_DISABLE_TELEMETRY"
# The packages that set the switch as they are imported.
_PACKAGES = ("server", "loom_extractor.stt")
# ONNX Runtime, and the packages that load it, or a copy of it they bundle, as they
# are imported.
_LIBRARIES = {"onnxruntime", "fastembed", "onnx_asr", "sherpa_onnx"}
# Calls that load a module by its name.
_BY_NAME = {"importorskip", "import_module", "__import__"}


def _child(
    code: str, scratch: Path, preset: str | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run `code` in a new interpreter under a home and a temporary directory of its
    own, the switch unset or `preset`; the process, and what it left in the two. Of
    this process's variables the interpreter gets `PATH` alone: the library also stays
    quiet where it sees a CI system's variable, and keeps its files elsewhere under a
    cache directory setting, and either would hide a missing switch."""
    home, tmp = scratch / "home", scratch / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONPATH": os.pathsep.join([str(_REPO), str(_REPO / "extractor")]),
        **dict.fromkeys(("HOME", "USERPROFILE"), str(home)),
        **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)),
    }
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # Python does not start without it
    if preset is not None:
        env[_SWITCH] = preset
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    left = sorted(str(p.relative_to(scratch)) for d in (home, tmp) for p in d.rglob("*"))
    return done, left


@pytest.mark.parametrize("package", _PACKAGES)
@pytest.mark.parametrize("preset", [None, "0", ""], ids=["unset", "0", "empty"])
def test_importing_the_package_sets_the_runtimes_switch(
    package: str, preset: str | None, tmp_path: Path
) -> None:
    """Over a value the process started with too: the library reads `0` and an empty
    value as on."""
    code = f"import os, {package}; print(os.environ.get('{_SWITCH}'))"
    done, _ = _child(code, tmp_path, preset)
    assert (done.returncode, done.stdout.strip()) == (0, "1"), done.stderr


@pytest.mark.parametrize("package", _PACKAGES)
def test_the_runtime_loaded_after_the_package_leaves_no_file(package: str, tmp_path: Path) -> None:
    if importlib.util.find_spec("onnxruntime") is None:
        pytest.skip("onnxruntime is not installed: uv sync --extra dev brings it")
    done, left = _child(f"import {package}, onnxruntime", tmp_path)
    assert done.returncode == 0, done.stderr
    assert not left, f"the runtime left {left}"


def _lines(tree: ast.Module) -> tuple[list[int], list[int]]:
    """The lines of `tree` that load a library, anywhere in it, by an import statement
    or by a literal name, and the lines that set the switch as the module is imported:
    a statement of the module itself that imports a package that sets it, or assigns
    `"1"` to it in `os.environ`."""
    loads, sets = [], []
    for node in ast.walk(tree):
        modules = _imported(node)
        if isinstance(node, ast.Call):
            func, first = node.func, node.args[0] if node.args else None
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if called in _BY_NAME and isinstance(first, ast.Constant):
                modules = [str(first.value)]
        if any(module.split(".")[0] in _LIBRARIES for module in modules):
            loads.append(node.lineno)
    for node in tree.body:
        imports = any(m == p or m.startswith(f"{p}.") for m in _imported(node) for p in _PACKAGES)
        if imports or ast.unparse(node) == f"os.environ['{_SWITCH}'] = '1'":
            sets.append(node.lineno)
    return sorted(loads), sorted(sets)


def _imported(node: ast.AST) -> list[str]:
    """The modules an import statement names: `from a import b` names `a` and `a.b`."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and not node.level:
        module = node.module or ""
        return [module, *(f"{module}.{alias.name}" for alias in node.names)]
    return []


def _set_first(source: str) -> bool | None:
    """Whether `source` sets the switch above its first load of a library; None when it
    loads none."""
    loads, sets = _lines(ast.parse(source))
    return (bool(sets) and sets[0] < loads[0]) if loads else None


def _loaders(root: Path, names: Iterable[str]) -> dict[str, bool]:
    """Each Python file of `names` under `root` that loads a library, and whether it
    sets the switch above its first load. A source archive has no list of what git
    tracks, so there no dot directory is read: a virtualenv made in it holds the
    libraries themselves."""
    found = {}
    listed = (root / ".git").exists()
    for name in names:
        hidden = not listed and any(part.startswith(".") for part in Path(name).parts)
        if not name.endswith(".py") or hidden or not (root / name).is_file():
            continue
        text = (root / name).read_text(encoding="utf-8", errors="replace")
        if not any(library in text for library in _LIBRARIES):
            continue
        set_first = _set_first(text)
        if set_first is not None:
            found[name] = set_first
    return found


def test_every_file_that_loads_the_runtime_has_the_switch_set_by_then() -> None:
    """A module of either package included: run as a script, it imports its package
    only where it says so."""
    loaders = _loaders(_REPO, tracked())
    stray = sorted(name for name, set_first in loaders.items() if not set_first)
    assert not stray, f"{stray} load the runtime before {_SWITCH} is set"
    # The scan sees each kind of loader there is: one in each package, a script that
    # sets the switch itself, and a load by name below an import of `server`.
    assert {
        "server/embedding/local.py",
        "extractor/loom_extractor/stt/vad.py",
        "tests/fixtures/media/make_clips.py",
        "tests/unit/test_local_models.py",
    } <= set(loaders)


def test_the_census_reads_a_dot_directory_only_where_git_lists_the_files(tmp_path: Path) -> None:
    names = [".venv/lib/onnxruntime/__init__.py", "tool.py"]
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("import onnxruntime\n")
    assert _loaders(tmp_path, names) == {"tool.py": False}  # a source archive
    (tmp_path / ".git").mkdir()
    assert _loaders(tmp_path, names) == dict.fromkeys(names, False)


def test_the_scan_sees_each_spelling() -> None:
    source = """import os
import onnxruntime as ort
from fastembed.text import TextEmbedding
pytest.importorskip("onnx_asr")
importlib.import_module("sherpa_onnx.audio")
runtime = __import__("onnxruntime")
from server.embedding import local
from loom_extractor import stt
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
import loom_extractor
from . import onnxruntime
"""
    assert _lines(ast.parse(source)) == ([2, 3, 4, 5, 6], [7, 8, 9])


_ASSIGNED = f'os.environ["{_SWITCH}"] = "1"'


@pytest.mark.parametrize(
    ("source", "set_first"),
    [
        ("import server\nimport fastembed\n", True),
        ("import fastembed\nimport server\n", False),
        (f"import os\n{_ASSIGNED}\ndef load():\n    import sherpa_onnx\n", True),
        (f'import os\nos.environ["{_SWITCH}"] = "0"\nimport onnxruntime\n', False),
        (f'child = {{}}\nchild["{_SWITCH}"] = "1"\nimport onnxruntime\n', False),
        ("if TYPE_CHECKING:\n    from server.core import ch\nimport fastembed\n", False),
        (f"def later():\n    {_ASSIGNED}\nimport fastembed\n", False),
        ("import json\n", None),
    ],
    ids=[
        "an import of the package above the load",
        "the load above it",
        "the assignment above a load inside a function",
        "another value",
        "another mapping",
        "an import for type checking only",
        "an assignment inside a function",
        "no load",
    ],
)
def test_a_file_passes_only_with_the_switch_set_above_its_first_load(
    source: str, set_first: bool | None
) -> None:
    assert _set_first(source) is set_first
