"""Fixture construction checks, not native Windows resolver execution."""

import importlib.util
import os
import subprocess
from pathlib import Path, PureWindowsPath

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "rust_native_paths", ROOT / "sdk/rust/tests/native_paths/check.py"
)
assert SPEC is not None and SPEC.loader is not None
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)


@pytest.mark.parametrize("link", ["nested-link", "file-link"])
def test_relative_link_target_uses_native_path_components(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str
) -> None:
    original = Path.symlink_to
    observed = []
    reads = []
    read_bytes = Path.read_bytes

    class FixtureChecked(Exception):
        pass

    def symlink(path: Path, target: str | Path, target_is_directory: bool = False) -> None:
        if path.name == link:
            # A Windows Path formats components before the native symlink call.
            native = os.fspath(PureWindowsPath(target)) if isinstance(target, Path) else target
            observed.append(native)
            assert "/" not in native, "relative reparse target retains forward slashes"
        original(path, target, target_is_directory=target_is_directory)

    def probe(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raw = bytes.fromhex(command[1])
        path = (
            raw.decode("utf-16-le", errors="surrogatepass") if os.name == "nt" else os.fsdecode(raw)
        )
        expected = "ok:" + HARNESS.native_bytes(Path(path).resolve(strict=False)).hex()
        return subprocess.CompletedProcess(command, 0, stdout=expected)

    def read(path: Path) -> bytes:
        data = read_bytes(path)
        reads.append((path, data))
        return data

    def unlink(path: Path, missing_ok: bool = False) -> None:
        assert path == tmp_path / "target" / "notes.md"
        assert reads == [(tmp_path / "file-link", b"content")]
        raise FixtureChecked

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "symlink_to", symlink)
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(HARNESS.subprocess, "run", probe)
    with pytest.raises(FixtureChecked):
        HARNESS.run_cases(tmp_path / "unused-probe", tmp_path)
    assert observed == [f"target\\{'nested' if link == 'nested-link' else 'notes.md'}"]
