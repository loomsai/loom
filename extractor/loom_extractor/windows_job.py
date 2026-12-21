"""Launch a single parser inside a capability-free Windows AppContainer.

The service starts this helper with only the three request pipes and a clean
environment. The parser inherits just those pipes. Both the container and the
job apply at process creation. Killing this helper closes the job's only handle,
so a timeout or cancellation stops the parser too.
"""

from __future__ import annotations

import ctypes as c
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes.wintypes import DWORD, HANDLE, WORD
from pathlib import Path
from typing import Any

assert sys.platform == "win32"

kernel = c.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.restype = HANDLE
kernel.GetStdHandle.restype = HANDLE
kernel.OpenProcess.restype = HANDLE
advapi = c.WinDLL("advapi32", use_last_error=True)
userenv = c.WinDLL("userenv", use_last_error=True)


class _Limits(c.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION, including the basic limits and IO counters."""

    _fields_ = (
        ("process_ticks", c.c_longlong),
        ("job_ticks", c.c_longlong),
        ("flags", DWORD),
        ("min_working_set", c.c_size_t),
        ("max_working_set", c.c_size_t),
        ("active_processes", DWORD),
        ("affinity", c.c_size_t),
        ("priority", DWORD),
        ("scheduling", DWORD),
        ("io", c.c_ulonglong * 6),
        ("process_memory", c.c_size_t),
        ("job_memory", c.c_size_t),
        ("peak_process", c.c_size_t),
        ("peak_job", c.c_size_t),
    )


class _Accounting(c.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION for one parser."""

    _fields_ = (
        ("times", c.c_longlong * 4),
        ("faults", DWORD),
        ("total", DWORD),
        ("active", DWORD),
        ("terminated_for_limit", DWORD),
    )


class _SecurityCapabilities(c.Structure):
    _fields_ = (("sid", HANDLE), ("capabilities", HANDLE), ("count", DWORD), ("reserved", DWORD))


class _StartupInfoEx(c.Structure):
    _fields_ = (
        ("size", DWORD),
        ("reserved", HANDLE),
        ("desktop", HANDLE),
        ("title", HANDLE),
        ("position_size_and_fill", DWORD * 7),
        ("flags", DWORD),
        ("show", WORD),
        ("reserved_size", WORD),
        ("reserved_data", HANDLE),
        ("stdin", HANDLE),
        ("stdout", HANDLE),
        ("stderr", HANDLE),
        ("attributes", HANDLE),
    )


class _ProcessInfo(c.Structure):
    _fields_ = (("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD))


def _check(result: Any) -> None:
    if not result:
        raise c.WinError(c.get_last_error())


@contextmanager
def profile(name: str) -> Iterator[None]:
    """Create a profile unique to this service and remove it when the service stops."""
    sid = HANDLE()
    result = userenv.CreateAppContainerProfile(name, name, name, None, 0, c.byref(sid))
    if result:
        raise OSError(f"cannot create parser AppContainer ({result})")
    advapi.FreeSid(sid)
    try:
        Path(profile_environment(name)["TEMP"]).mkdir(exist_ok=True)
        yield
    finally:
        result = userenv.DeleteAppContainerProfile(name)
        if result:
            raise OSError(f"cannot remove parser AppContainer ({result})")


def container_sid(name: str) -> str:
    """The identity of the service's parser profile."""
    sid = HANDLE()
    result = userenv.DeriveAppContainerSidFromAppContainerName(name, c.byref(sid))
    if result:
        raise OSError(f"cannot derive AppContainer identity ({result})")
    text = c.c_wchar_p()
    try:
        _check(advapi.ConvertSidToStringSidW(sid, c.byref(text)))
        assert text.value
        return text.value
    finally:
        kernel.LocalFree(text)
        advapi.FreeSid(sid)


def profile_environment(name: str) -> dict[str, str]:
    """The helper needs the host base. Windows appends Packages/<name>/AC
    when it builds the AppContainer environment for the parser.
    """
    path = c.c_wchar_p()
    result = userenv.GetAppContainerFolderPath(container_sid(name), c.byref(path))
    if result or not path.value:
        raise OSError(f"cannot locate parser AppContainer ({result})")
    try:
        temp = str(Path(path.value) / "Temp")
        return {"LOCALAPPDATA": os.environ["LOCALAPPDATA"], "TEMP": temp, "TMP": temp}
    finally:
        c.WinDLL("ole32").CoTaskMemFree(path)


def check_container() -> None:
    """Refuse direct launches of the parser outside the container."""
    token = HANDLE()
    _check(advapi.OpenProcessToken(HANDLE(-1), 8, c.byref(token)))  # TOKEN_QUERY
    try:
        inside, size = DWORD(), DWORD()
        # TokenIsAppContainer
        _check(advapi.GetTokenInformation(token, 29, c.byref(inside), 4, c.byref(size)))
        if not inside.value:
            raise OSError("the parser is not in an AppContainer")
    finally:
        kernel.CloseHandle(token)


def _limit(job: HANDLE, limits: str) -> None:
    values = json.loads(limits)
    info = _Limits()
    # PROCESS_TIME | ACTIVE_PROCESS | PROCESS_MEMORY | KILL_ON_JOB_CLOSE
    info.flags = 0x2 | 0x8 | 0x100 | 0x2000
    info.active_processes = 1
    info.process_ticks = values["cpu_s"] * 10_000_000
    info.process_memory = values["memory_bytes"]
    _check(kernel.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)))


def _start(path: Path, sid: HANDLE, job: HANDLE, limits: str) -> _ProcessInfo:
    handles = (HANDLE * 3)(*(kernel.GetStdHandle(n) for n in (-10, -11, -12)))
    for handle in handles:
        if not handle:
            raise OSError("missing parser pipe")
        os.set_handle_inheritable(handle, True)
    info = _StartupInfoEx(size=c.sizeof(_StartupInfoEx), flags=0x100)  # STARTF_USESTDHANDLES
    info.stdin, info.stdout, info.stderr = handles
    attributes = {
        0x20002: handles,  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
        0x20009: _SecurityCapabilities(sid),  # SECURITY_CAPABILITIES
        0x2000D: job,  # JOB_LIST
    }
    size = c.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, len(attributes), 0, c.byref(size))
    buffer = c.create_string_buffer(size.value)
    info.attributes = c.addressof(buffer)
    _check(kernel.InitializeProcThreadAttributeList(buffer, len(attributes), 0, c.byref(size)))
    try:
        for key, value in attributes.items():
            _check(
                kernel.UpdateProcThreadAttribute(
                    buffer, 0, key, c.byref(value), c.sizeof(value), None, None
                )
            )
        binary = str(path / "python.exe")
        cmd = subprocess.list2cmdline([binary, "-I", "-B", "-m", "loom_extractor.child", limits])
        child = _ProcessInfo()
        # EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW
        _check(
            kernel.CreateProcessW(
                binary,
                c.create_unicode_buffer(cmd),
                None,
                None,
                True,
                0x80000 | 0x8000000,
                None,
                str(path),
                c.byref(info),
                c.byref(child),
            )
        )
        return child
    finally:
        kernel.DeleteProcThreadAttributeList(buffer)


# Native decoder crashes have the same refusal as a signal on Unix.
# Leave loader errors such as a missing DLL retryable.
_DECODER_FAULTS = {
    0xC0000005,  # access violation
    0xC0000017,  # out of memory
    0xC000001D,  # illegal instruction
    *range(0xC000008C, 0xC0000097),  # bounds, arithmetic and privileged instructions
    0xC00000FD,  # stack overflow
    0xC000012D,  # commit limit
    0xC0000374,  # heap corruption
    0xC0000409,  # stack buffer overrun
    0xC0000602,  # fail fast
}


def _exit_code(job: HANDLE, process: HANDLE) -> int:
    code = DWORD()
    _check(kernel.GetExitCodeProcess(process, c.byref(code)))
    info = _Accounting()
    _check(kernel.QueryInformationJobObject(job, 1, c.byref(info), c.sizeof(info), None))
    if info.terminated_for_limit or code.value in _DECODER_FAULTS:
        return 4  # child.EXIT_RESOURCE_LIMIT. This helper runs without site-packages.
    return int(code.value)


def _run_parser(path: Path, sid: HANDLE, job: HANDLE, limits: str) -> int:
    # The extractor enforces the wall timeout. Its forced exit must close
    # the job too, even if the parser is blocked and uses no CPU.
    owner = HANDLE(kernel.OpenProcess(0x100000, False, os.getppid()))  # SYNCHRONIZE
    _check(owner)
    try:
        process = _start(path, sid, job, limits)
        kernel.CloseHandle(HANDLE(process.thread))
        handle = HANDLE(process.process)
        try:
            stopped = kernel.WaitForMultipleObjects(2, (HANDLE * 2)(handle, owner), False, -1)
            if stopped == 1:
                return 1  # The extractor exited first.
            if stopped != 0:
                raise c.WinError(c.get_last_error())
            return _exit_code(job, handle)
        finally:
            kernel.CloseHandle(handle)
    finally:
        kernel.CloseHandle(owner)


def run(path: Path, limits: str) -> int:
    sid = HANDLE()
    _check(advapi.ConvertStringSidToSidW(container_sid(path.name), c.byref(sid)))
    job = HANDLE(kernel.CreateJobObjectW(None, None))
    _check(job)
    try:
        _limit(job, limits)
        return _run_parser(path, sid, job, limits)
    finally:
        kernel.CloseHandle(job)
        kernel.LocalFree(sid)


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]), sys.argv[2]))
