#!/usr/bin/env python3
"""Run with CPython 3.14: python sdk/rust/tests/native_paths/check.py --toolchain stable."""

import argparse
import contextlib
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path


def native_bytes(path: str | Path) -> bytes:
    text = os.fspath(path)
    if os.name == "nt":
        return text.encode("utf-16-le", errors="surrogatepass")
    return os.fsencode(text)


def windows_privilege() -> None:
    """Enable the runner token's symlink privilege; do not use Developer Mode."""
    import ctypes
    from ctypes import wintypes

    class Luid(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]

    class Privileges(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("luid", Luid), ("attributes", wintypes.DWORD)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.LookupPrivilegeValueW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(Luid),
    ]
    advapi.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE,
        wintypes.BOOL,
        ctypes.POINTER(Privileges),
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x20 | 0x8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        privileges = Privileges(count=1, attributes=2)
        if not advapi.LookupPrivilegeValueW(
            None, "SeCreateSymbolicLinkPrivilege", ctypes.byref(privileges.luid)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        ctypes.set_last_error(0)
        if (
            not advapi.AdjustTokenPrivileges(token, False, ctypes.byref(privileges), 0, None, None)
            or ctypes.get_last_error()
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if not kernel.CloseHandle(token):
            raise ctypes.WinError(ctypes.get_last_error())


@contextlib.contextmanager
def held_reparse_point(path: Path, share: int = 0):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # A read handle conflicts with the resolver's share=0 lookup even when share=7.
    handle = kernel.CreateFileW(str(path), 0x80000000, share, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def run_cases(binary: Path, root: Path) -> None:
    count = 0
    failures = []

    def compare(label: str, path: str | Path) -> None:
        nonlocal count
        count += 1
        try:
            expected = "ok:" + native_bytes(Path(path).resolve(strict=False)).hex()
        except OSError as error:
            expected = f"error:{error.winerror if os.name == 'nt' else error.errno}"
        result = subprocess.run(
            [str(binary), native_bytes(path).hex()],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        if result != expected:
            failures.append(
                f"{label}: {os.fspath(path)!r}\n  Python: {expected}\n  Rust:   {result}"
            )

    (root / "target" / "nested").mkdir(parents=True)
    (root / "other").mkdir()
    file = root / "target" / "notes.md"
    file.write_bytes(b"content")
    for name in ["space #%.md", "\u4e2d\u6587.tar.gz", ".hidden"]:
        path = root / name
        path.write_bytes(b"content")
        compare("special filename", path)
    for path in [
        "",
        ".",
        "missing/../.",
        "target/notes.md",
        "target/../target/notes.md",
        "missing/../target/notes.md",
        "target/notes.md/child/..",
        "target/notes.md/child",
        "missing/child",
    ]:
        compare("normal or missing", path)
    (root / "alias").symlink_to("target", target_is_directory=True)
    (root / "nested-link").symlink_to(Path("target") / "nested", target_is_directory=True)
    (root / "absolute").symlink_to(root / "target", target_is_directory=True)
    (root / "dangling").symlink_to("missing", target_is_directory=True)
    (root / "file-link").symlink_to(Path("target") / "notes.md")
    for path in [
        "alias/notes.md",
        "nested-link/../notes.md",
        "absolute/notes.md",
        "missing/../alias/notes.md",
        "dangling/../alias/notes.md",
        "alias/missing/../../alias/notes.md",
        "alias/../alias/notes.md",
        "file-link/child/..",
    ]:
        compare("symlink", path)
    assert (root / "file-link").read_bytes() == b"content"
    file.unlink()
    for path in ["file-link", "alias/notes.md", "absolute/notes.md"]:
        compare("read then delete target", path)
    (root / "other" / "notes.md").write_bytes(b"second")
    (root / "alias").unlink()
    (root / "alias").symlink_to("other", target_is_directory=True)
    compare("retargeted link", "alias/notes.md")

    if os.name == "nt":
        import _winapi
        from nt import _getfinalpathname

        # The system's final-path API supplies this prefix, not a lexical guess.
        explicit_root = Path(_getfinalpathname(str(root)))
        assert str(explicit_root).startswith("\\\\?\\")
        explicit_target = explicit_root / "explicit-target.md"
        explicit_target.write_bytes(b"content")
        link = root / "explicit-link.md"
        link.symlink_to(explicit_target)
        for path in [explicit_target, link, explicit_root / link.name]:
            compare("explicit and system prefix", path)
        assert link.read_bytes() == b"content"
        explicit_target.unlink()
        for path in [link, explicit_root / link.name]:
            compare("deleted explicit target", path)
        # Both resolvers see the same held handle and deleted target.
        for share in [0, 7]:
            for held in [root / "file-link", link]:
                with held_reparse_point(held, share):
                    compare(f"held link share={share}", held)
                    compare(f"held explicit link share={share}", explicit_root / held.name)
        held_file = root / "Held Case.md"
        held_file.write_bytes(b"content")
        with held_reparse_point(held_file):
            compare("held file casing", str(held_file).swapcase())
        for path in [
            str(root)[2:] + "\\other\\notes.md",
            root.drive + "other\\notes.md",
            root.drive + ".",
            "nul",
            explicit_root / "missing. ",
            explicit_root / "other/notes.md",
        ]:
            compare("drive root or prefix", path)
        unusual = explicit_root / "trailing. "
        unusual.write_bytes(b"content")
        try:
            compare("verbatim trailing name", unusual)
        finally:
            unusual.unlink()
        junction = root / "junction"
        _winapi.CreateJunction(str(root / "other"), str(junction))
        for path in [junction, junction / "notes.md", junction / "missing"]:
            compare("junction", path)
        junction_target = root / "junction-target"
        junction_target.mkdir()
        (junction_target / "notes.md").write_bytes(b"content")
        removed_junction = root / "removed-junction"
        _winapi.CreateJunction(str(junction_target), str(removed_junction))
        assert (removed_junction / "notes.md").read_bytes() == b"content"
        (junction_target / "notes.md").unlink()
        junction_target.rmdir()
        for path in [
            removed_junction,
            removed_junction / "notes.md",
            explicit_root / removed_junction.name / "notes.md",
        ]:
            compare("read then delete junction target", path)
        long = explicit_root
        for _ in range(20):
            long /= "long-directory"
        long.mkdir(parents=True)
        (long / "notes.md").write_bytes(b"content")
        assert len(str(long)) > 260
        for path in [long / "notes.md", long / "missing", str(long / "notes.md")[4:]]:
            compare("long path", path)
        compare("unpaired surrogate", str(root / "raw-") + "\ud800")
        compare("embedded NUL", str(root / "raw-") + "\0")
    else:
        for name, target in [("self", "self"), ("a", "b"), ("b", "a"), ("growing", "self/child")]:
            (root / name).symlink_to(target)
        for path in ["self", "self/file", "a", "b", "a/../alias/notes.md", "growing"]:
            compare("symlink cycle", path)
        for index in range(300):
            target = "other/notes.md" if index == 299 else f"chain-{index + 1}"
            (root / f"chain-{index}").symlink_to(target)
        compare("long symlink chain", "chain-0")
        for path in [
            "//",
            "//server/share",
            "//server/share/../notes.md",
            "/" + str(root / "other/notes.md"),
            "///",
            "///server/share",
            os.fsdecode(os.fsencode(root) + b"/raw-\xff"),
        ]:
            compare("native path bytes", path)
        private = root / "private"
        private.mkdir()
        (private / "notes.md").write_bytes(b"content")
        (private / "link").symlink_to("../other")
        assert (private / "notes.md").read_bytes() == b"content"
        private.chmod(0)
        try:
            if os.access(private, os.X_OK):
                raise RuntimeError("permission-denied fixture requires an unprivileged user")
            for path in [
                "private/notes.md",
                "private/link/notes.md",
                "private/missing/../../other",
            ]:
                compare("permission denied after read", path)
        finally:
            private.chmod(0o700)

    print(f"{count} native {platform.system()} differential cases")
    if failures:
        raise AssertionError("\n".join(failures))


def main() -> None:
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 14):
        raise RuntimeError("the path oracle requires CPython 3.14")
    if os.name not in {"nt", "posix"}:
        raise RuntimeError("native Windows or Unix is required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toolchain", default="stable")
    args = parser.parse_args()
    print(f"Oracle: {sys.version}", flush=True)
    if os.name == "nt":
        windows_privilege()
    source = Path(__file__).resolve().with_name("probe.rs")
    with tempfile.TemporaryDirectory(prefix="loom-native-paths-") as directory:
        build = Path(directory).resolve()
        suffix = ".exe" if os.name == "nt" else ""
        binary = build / f"resolve{suffix}"
        tests = build / f"path-tests{suffix}"
        command = ["rustc", f"+{args.toolchain}", "--edition=2021", "-Dwarnings", str(source)]
        subprocess.run(["rustc", f"+{args.toolchain}", "--version"], check=True, timeout=30)
        # Including the source runs every existing resolver test, including native-only tests.
        subprocess.run([*command, "--test", "-o", str(tests)], check=True, timeout=120)
        subprocess.run([str(tests), "--test-threads=1"], check=True, timeout=120)
        subprocess.run([*command, "-o", str(binary)], check=True, timeout=120)
        root = build / "fixtures"
        root.mkdir()
        previous = Path.cwd()
        try:
            os.chdir(root)
            run_cases(binary, root)
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    main()
