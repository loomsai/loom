"""One extraction in a process of its own: `python -P -m loom_extractor.child
<limits JSON>`, with the request as the first line of stdin (`{"format",
"name", "options"}`) and the source bytes after it. Before it reads stdin
the process checks its confinement and resource limits. It writes
the artifact JSON to stdout and exits 0, or writes `{"error": {"code",
"message"}}` and exits 3.

On Linux and macOS the service starts it in `/` with only `PYTHONPATH`, `PATH`, `LC_ALL` and the
native libraries' thread and allocator settings (`service._NATIVE_ENV`) in its
environment, so a parser does not see the service's token, and with the
request off its command line, so no other local user sees the file's name.
On Windows a job and an AppContainer confine it before its first instruction.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import platform
import signal
import site
import struct
import sys
import sysconfig
from typing import Any

from loom_extractor import ocr
from loom_extractor.source import ExtractionError, Options, extract

EXIT_REFUSED = 3
EXIT_RESOURCE_LIMIT = 4
_PR_SET_PDEATHSIG = 1
_PR_SET_DUMPABLE = 4
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2


def _prctl(option: int, value: int, name: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), f"prctl({name}, {value}) failed")


def no_new_privileges() -> None:
    """No exec from this process or its children gains privileges (setuid, file
    capabilities). Kept across fork and exec."""
    _prctl(_PR_SET_NO_NEW_PRIVS, 1, "PR_SET_NO_NEW_PRIVS")


def die_with_parent(parent: int) -> None:
    """Linux: this process is killed when the service that started it (`parent`)
    ends, so it does not outlive a service killed before it could stop it: outside a
    container, whose PID namespace would end with the service, nothing else would.
    One whose parent is already gone exits at once."""
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, "PR_SET_PDEATHSIG")
    if os.getppid() != parent:
        os._exit(1)


def no_dump() -> None:
    """Mark this process non-dumpable: a process of the same user can then not
    read its environment, memory or open files through /proc or ptrace. A
    child starts dumpable again after exec, so each one calls this itself."""
    _prctl(_PR_SET_DUMPABLE, 0, "PR_SET_DUMPABLE")


# The "socket filter", which refuses more than sockets: on each architecture the
# image is built for, the audit arch and the syscalls a child is refused (seccomp
# filters see raw numbers). Those that make a socket (io_uring can too), the
# direct ways into another process's memory or sockets, and System V IPC, whose
# keys and ids name another process's shared memory, semaphores and queues (a
# desktop's X11 shared memory among them) and which Landlock does not cover.
# /proc/<pid>/mem is a file, so a sibling still dumpable (with
# LOOM_EXTRACTOR_CONCURRENCY above 1) stays reachable that way.
_NO_SOCKETS = {
    # socket, socketpair, io_uring_setup, ptrace, process_vm_readv/writev, pidfd_getfd;
    # shmget, shmat, shmctl, semget, semop, semctl, semtimedop, msgget, msgsnd, msgrcv, msgctl
    "x86_64": (
        0xC000003E,
        (41, 53, 425, 101, 310, 311, 438, 29, 30, 31, 64, 65, 66, 220, 68, 69, 70, 71),
    ),
    "aarch64": (
        0xC00000B7,
        (198, 199, 425, 117, 270, 271, 438, 194, 196, 195, 190, 193, 191, 192, 186, 189, 188, 187),
    ),
}
_X32_BIT = 0x40000000  # an x86_64 process can still call the x32 ABI's numbers
# A process held to threads (the transcriber's model process, `no_sockets(threads_only=True)`):
# fork and vfork (x86_64 alone has them) and a clone that starts no thread fail with EPERM;
# clone3 passes its flags in memory a filter cannot read, so it fails with ENOSYS and glibc
# starts each thread with clone. Execution is closed by Landlock.
_FORKS = {"x86_64": (57, 58), "aarch64": ()}
_CLONE = {"x86_64": 56, "aarch64": 220}
_CLONE3 = 435
CLONE_THREAD = 0x00010000
_LD_W_ABS, _JEQ, _JGE, _JSET, _RET = 0x20, 0x15, 0x35, 0x45, 0x06
_ALLOW, _KILL = 0x7FFF0000, 0x80000000
# The filter encodes Linux error numbers even when built on another platform.
_EPERM, _ENOSYS = 0x00050000 | 1, 0x00050000 | 38


def _bpf(code: int, k: int, jt: int = 0, jf: int = 0) -> bytes:
    return struct.pack("=HBBI", code, jt, jf, k)


def socket_filter(machine: str) -> tuple[int, tuple[int, ...]]:
    """(audit arch, the syscalls a child is refused) on `machine`; an OSError for
    an architecture with no filter, which the service refuses to start on."""
    if machine not in _NO_SOCKETS:
        raise OSError(f"no socket filter for {machine}: the extractor runs on x86_64 or aarch64")
    return _NO_SOCKETS[machine]


def filter_program(machine: str, *, threads_only: bool = False) -> bytes:
    """The classic-BPF program `no_sockets` installs on `machine`: another
    architecture's numbers kill the process, each refused call (and on x86_64
    every x32 number) answers EPERM, and with `threads_only` fork, vfork and a
    clone without CLONE_THREAD answer EPERM and clone3 ENOSYS; the rest is allowed."""
    arch, calls = socket_filter(machine)
    prog = [_bpf(_LD_W_ABS, 4), _bpf(_JEQ, arch, 1, 0), _bpf(_RET, _KILL), _bpf(_LD_W_ABS, 0)]
    # Each check returns its answer when it matches, else skips that return.
    if machine == "x86_64":
        prog += [_bpf(_JGE, _X32_BIT, 0, 1), _bpf(_RET, _EPERM)]
    refused = list(calls) + (list(_FORKS[machine]) if threads_only else [])
    for nr in refused:
        prog += [_bpf(_JEQ, nr, 0, 1), _bpf(_RET, _EPERM)]
    if threads_only:
        prog += [_bpf(_JEQ, _CLONE3, 0, 1), _bpf(_RET, _ENOSYS)]
        # clone: its first argument's low word holds the flags.
        prog += [
            _bpf(_JEQ, _CLONE[machine], 0, 3),
            _bpf(_LD_W_ABS, 16),
            _bpf(_JSET, CLONE_THREAD, 1, 0),
            _bpf(_RET, _EPERM),
        ]
    return b"".join([*prog, _bpf(_RET, _ALLOW)])


def no_sockets(*, threads_only: bool = False) -> None:
    """A seccomp filter on this process and all it starts: making a socket, using
    ptrace or process_vm_* on another process, or any System V IPC fails with
    EPERM, so an extraction a hostile source has taken over reaches no address, the
    Loom server on its network included, and no other process's memory. With
    `threads_only` it may start threads and no process (`filter_program`). Needs
    no-new-privileges (set first) and no privilege. Another architecture refuses to
    extract."""
    program = filter_program(platform.machine(), threads_only=threads_only)
    filters = ctypes.create_string_buffer(program)
    fprog = struct.pack("@HP", len(program) // 8, ctypes.addressof(filters))  # struct sock_fprog
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.c_char_p(fprog), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_SECCOMP) failed")


def _prefixes() -> list[str]:
    return [sys.prefix, sys.base_prefix]


def _module_paths(pythonpath: str) -> list[str]:
    found = [*site.getsitepackages(), *pythonpath.split(os.pathsep)]
    found += [sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")]
    return [p for p in found if p]


def module_roots(pythonpath: str) -> set[str]:
    """The directories a child imports modules from: the standard library,
    site-packages and the child's `pythonpath` (where the service found this package).
    Not every `sys.path` entry: an editable install puts its checkout there, `.env`
    included."""
    return {r for r in map(os.path.realpath, _module_paths(pythonpath)) if os.path.isdir(r)}


def _named_paths(pythonpath: str) -> list[str]:
    """The `module_roots` and the interpreter's and the environment's prefixes, as
    Python names them: through any symbolic link."""
    return [*_module_paths(pythonpath), *_prefixes()]


def import_roots(pythonpath: str) -> set[str]:
    """The directories Python loads a child from: `module_roots` and the
    interpreter's and the environment's prefixes."""
    return {r for r in map(os.path.realpath, _named_paths(pythonpath)) if os.path.isdir(r)}


def home_dir() -> str:
    """This user's home directory from the password database, symbolic links resolved
    (Linux and macOS)."""
    import pwd

    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


def read_roots(private: str = "") -> list[str]:
    """The `import_roots` this child reads. A directory at or above the home
    directory would open all of it again, so none is, nor one inside `private`. On
    Linux none at or above `private` either, as Landlock has no deny rule to close
    it; macOS denies `private` last (`seatbelt_profile`) and keeps such a root. The
    service refuses a `private` that holds a root, and on Linux one inside a root
    (`__main__.refuse_unconfinable`)."""
    if sys.platform == "win32":
        raise OSError("a Windows parser reads from its AppContainer runtime")
    inside = os.path.realpath(private) if private else ""
    closed = [home_dir()] + ([inside] if inside and sys.platform != "darwin" else [])
    return sorted(
        r
        for r in import_roots(os.environ.get("PYTHONPATH", ""))
        if all(os.path.commonpath([r, c]) != r for c in closed)
        and not (inside and os.path.commonpath([r, inside]) == inside)
    )


# What a macOS child is refused (Seatbelt; the kernel applies the last rule that
# matches): any network use, a new process, a Mach service (the user directory,
# DNS), writing a file, another process's POSIX or System V shared memory, opening
# a device driver (IOKit), signalling another process, and reading another
# process's arguments and environment (sysctl kern.procargs2). A rule filtered to
# `(target others)` refuses nothing, and the sysctl's deny holds only beside a
# process-info deny, so both are refused outright and allowed for the child itself.
# It reads only the system's files (`MACOS_READS`) and the directories Python loads
# it from (`read_roots`); its working directory, /, the symbolic links /etc, /var
# and /tmp, and those on the way to a root (`root_links`) resolve.
_SEATBELT = """(version 1)
(allow default)
(deny network*)
(deny process-fork)
(deny process-exec)
(deny mach-lookup)
(deny file-write*)
(deny ipc-posix-shm* ipc-sysv* iokit-open*)
(deny signal)
(allow signal (target self))
(deny process-info*)
(allow process-info* (target self))
(deny sysctl-read (sysctl-name-prefix "kern.procargs"))
(deny file-read*)
(allow file-read* {reads})
(allow file-read-metadata (literal "/") (literal "/etc") (literal "/var") (literal "/tmp"){links})
"""
# What a confined macOS child may read beside `read_roots`: the system's libraries,
# frameworks and shared data, its configuration and time zones, a few devices, and
# Homebrew's installed software (Tesseract, its models and the libraries they link)
# under /opt/homebrew and /usr/local, not Homebrew's var or etc, nor the rest of
# /usr/local or of the volumes under /System/Volumes.
MACOS_READS = (
    "/System/Library",
    "/usr/lib",
    "/usr/share",
    "/private/etc",
    "/private/var/db/timezone",
    "/opt/homebrew/Cellar",
    "/opt/homebrew/opt",
    "/opt/homebrew/lib",
    "/opt/homebrew/share",
    "/usr/local/Cellar",
    "/usr/local/opt",
    "/usr/local/lib",
    "/usr/local/share",
)
# The devices a child reads on either system, each a file rule, not /dev: there a
# child would read the user's POSIX shared memory (/dev/shm on Linux) and terminals.
DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")


def _quoted(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def root_links(roots: list[str]) -> list[str]:
    """The symbolic links on the way to `roots` as Python names them, and on the way to
    each link's target, each at the path the kernel reads it from. Seatbelt follows a
    link only when the link's metadata may be read, and uv names an interpreter through
    a link to the installed version."""
    links: set[str] = set()
    named = _named_paths(os.environ.get("PYTHONPATH", ""))
    pending = [p for p in named if os.path.realpath(p) in roots]
    while pending:
        # Not abspath: `..` after a link climbs out of where the link leads.
        parts = os.path.join(os.getcwd(), pending.pop()).split(os.sep)
        for end in range(2, len(parts) + 1):
            step = os.sep.join(parts[:end])
            if os.path.islink(step):
                parent = os.path.realpath(os.path.dirname(step))
                link = os.path.join(parent, os.path.basename(step))
                if link not in links:  # a link seen before is walked once, a loop ends
                    links.add(link)
                    pending.append(os.path.join(parent, os.readlink(step)))
    return sorted(links)


def seatbelt_profile(private: str = "") -> str:
    """The Seatbelt profile `sandbox` applies; the private directory's deny comes
    last, so a root that holds it does not open it."""
    roots = read_roots(private)
    reads = [f"(subpath {_quoted(r)})" for r in (*MACOS_READS, *roots)]
    reads += [f"(literal {_quoted(d)})" for d in DEVICES]
    links = "".join(f" (literal {_quoted(link)})" for link in root_links(roots))
    profile = _SEATBELT.format(reads=" ".join(reads), links=links)
    if private:
        profile += f"(deny file-read* (subpath {_quoted(os.path.realpath(private))}))\n"
    return profile


def sandbox(private: str = "") -> None:
    """macOS: a Seatbelt profile on this process (`seatbelt_profile`), kept for its
    life; an extraction a hostile source takes over reaches no address, starts no
    process, writes no file, signals no other process, reads no other process's
    arguments or environment (the service's token), and reads no file outside the
    system's and Python's (the user's home directory, temporary files, other
    volumes), nor any in `private` (the supervisor's data directory, where it keeps
    its key)."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    error = ctypes.c_char_p()
    profile = seatbelt_profile(private).encode()
    if lib.sandbox_init(profile, ctypes.c_uint64(0), ctypes.byref(error)) != 0:
        message = (error.value or b"").decode(errors="replace")
        lib.sandbox_free_error(error)
        raise OSError(f"sandbox_init failed: {message}")


# Landlock (Linux 5.13 and later): the same syscall numbers on x86_64 and aarch64.
_LANDLOCK_CREATE_RULESET, _LANDLOCK_ADD_RULE, _LANDLOCK_RESTRICT_SELF = 444, 445, 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1
_FS_WRITE_FILE, _FS_READ_FILE, _FS_READ_DIR = 1 << 1, 1 << 2, 1 << 3
_FS_ABI1 = (1 << 13) - 1  # execute, write, read, and every remove and make right
_FS_TRUNCATE = 1 << 14  # ABI 3
_SCOPE_SIGNAL = 1 << 1  # ABI 6: no signal to a process outside the ruleset's domain
if sys.platform == "linux":
    _O_PATH = os.O_PATH  # a rule's directory, opened to be named, not read
else:
    _O_PATH = 0
# What a confined Linux child may read beside `read_roots` and `DEVICES`: the
# system's libraries, its configuration (the loader's cache, the locale, Tesseract's
# models under /usr), itself, and the CPU layout numpy and BLAS read. Landlock has
# no deny rule, so the service refuses a private directory at, above or under one.
LINUX_READS = (
    "/usr",
    "/lib",
    "/lib64",
    "/etc",
    "/proc/self",
    "/sys/devices/system/cpu",
)


def _syscall(nr: int, *args: object) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return int(libc.syscall(ctypes.c_long(nr), *args))


def landlock_abi() -> int:
    """The kernel's Landlock ABI version, or 0 when it has none (an older kernel, a
    kernel built or booted without it, or a seccomp profile that refuses the call)."""
    if sys.platform != "linux":
        return 0
    flags = ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION)
    version = _syscall(_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), flags)
    return max(version, 0)


def restrict_reads(roots: list[str]) -> None:
    """Linux: a Landlock ruleset on this process and all it starts, under which it
    reads only under `roots` and the `DEVICES`, writes only to /dev/null, creates,
    removes or executes nothing, and from Linux 6.12 (ABI 6) signals no process but
    itself and what it starts. Needs no-new-privileges (set first) and no privilege."""
    if sys.platform != "linux":
        raise OSError("Landlock requires Linux")
    abi = landlock_abi()
    if abi < 1:
        raise OSError("Landlock is not available: the kernel cannot confine reads")
    handled = _FS_ABI1 | (_FS_TRUNCATE if abi >= 3 else 0)
    # struct landlock_ruleset_attr: handled_access_fs, then (ABI 4) handled_access_net
    # and (ABI 6) scoped; a shorter struct is an older ABI's.
    attr = (
        struct.pack("=QQQ", handled, 0, _SCOPE_SIGNAL) if abi >= 6 else struct.pack("=Q", handled)
    )
    ruleset = _syscall(_LANDLOCK_CREATE_RULESET, attr, ctypes.c_size_t(len(attr)), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")
    try:
        rules = [(r, _FS_READ_FILE | _FS_READ_DIR) for r in roots]
        # A file's rule takes file rights only: READ_DIR on one is EINVAL.
        rules += [(d, _FS_READ_FILE | (_FS_WRITE_FILE if d == "/dev/null" else 0)) for d in DEVICES]
        for path, access in rules:
            try:
                fd = os.open(path, _O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                beneath = struct.pack("=Qi", access, fd)  # landlock_path_beneath_attr
                if _syscall(_LANDLOCK_ADD_RULE, ruleset, _LANDLOCK_RULE_PATH_BENEATH, beneath, 0):
                    raise OSError(ctypes.get_errno(), f"landlock_add_rule({path}) failed")
            finally:
                os.close(fd)
        if _syscall(_LANDLOCK_RESTRICT_SELF, ruleset, 0) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
    finally:
        os.close(ruleset)


def confine(
    private: str = "",
    *,
    landlock: bool = False,
    reads: tuple[str, ...] = (),
    threads_only: bool = False,
) -> None:
    """On Linux: no-new-privileges, non-dumpable, with a `private` directory or
    `landlock` the Landlock read allowlist (`restrict_reads`, `reads` added to its
    roots), and the socket filter (`no_sockets`, `threads_only` passed on); on macOS
    the Seatbelt profile. On Windows verify the AppContainer before reading stdin."""
    if sys.platform == "win32":
        from loom_extractor.windows_job import check_container

        check_container()
        return
    if sys.platform == "darwin":
        sandbox(private)
        return
    if sys.platform != "linux":
        raise OSError(
            f"no confinement for {sys.platform}: the extractor runs on Linux, macOS or Windows"
        )
    no_new_privileges()
    no_dump()
    if private or landlock:
        restrict_reads(read_roots(private) + list(LINUX_READS) + list(reads))
    no_sockets(threads_only=threads_only)


def limit(memory_bytes: int, cpu_s: int, *, nproc: bool = True) -> None:
    """This process's resource limits: its address space (Linux), CPU seconds,
    no file written and no core dump, and with `nproc` no process or thread."""
    if sys.platform == "win32":
        raise OSError("a Windows parser requires a job before it starts")
    import resource

    # macOS refuses an address-space limit: the service holds the child to its memory there.
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # No process of its own, and on Linux no thread (the kernel holds every user to it
    # but root and CAP_SYS_RESOURCE or CAP_SYS_ADMIN; macOS counts no threads here):
    # nothing a parser starts outlives its extraction.
    if nproc:
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))


def _refuse(code: str, message: str) -> int:
    sys.stdout.buffer.write(json.dumps({"error": {"code": code, "message": message}}).encode())
    return EXIT_REFUSED


def _probe(private: str) -> int:
    """Run before accepting any requests, using the same job as every extraction."""
    if private:
        try:
            os.listdir(private)
        except PermissionError:
            pass
        else:
            raise OSError("the parser can list the private directory")
    import tempfile

    with tempfile.TemporaryFile(dir=os.environ["TEMP"]) as scratch:
        scratch.write(b"x")
    sys.stdout.buffer.write(b"confined")
    return 0


def main(argv: list[str]) -> int:
    limits = json.loads(argv[1])
    confine(limits.get("private_dir", ""))
    if sys.platform != "win32":  # The Windows job sets both before process creation.
        limit(limits["memory_bytes"], limits["cpu_s"])
    elif limits.get("probe"):
        return _probe(limits["private_dir"])
    ocr.configure(**limits["ocr"])
    # sqlglot warns once per statement it falls back on, pypdf on each repair it
    # makes; coverage records what was lost.
    logging.getLogger("sqlglot").setLevel(logging.ERROR)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    req: dict[str, Any] = json.loads(sys.stdin.buffer.readline())
    data = sys.stdin.buffer.read()
    opts = req["options"]
    try:
        artifact = extract(
            data,
            req["name"],
            Options(
                format=req["format"],
                encoding=opts.get("encoding", ""),
                sql_dialect=opts.get("sql_dialect", ""),
            ),
        )
        out = artifact.to_json()
    except ExtractionError as e:
        return _refuse(e.code, str(e))
    except MemoryError:
        return _refuse("resource_limit", "the extraction ran out of its memory limit")
    except ImportError:
        raise  # a parser's dependency missing from this install: the service's fault
    except Exception as e:  # noqa: BLE001 — a parser's defect is this source's failure, and repeats
        return _refuse("corrupt", f"the parser failed on this file: {type(e).__name__}")
    sys.stdout.buffer.write(out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except MemoryError:  # Even reading the source or writing the refusal can exhaust the limit.
        sys.exit(EXIT_RESOURCE_LIMIT)
