"""This process's provider-participant id and the tag its ClickHouse queries carry.

Every ClickHouse client the process opens names the id in its HTTP User-Agent,
so `system.processes` says whether a participant that stopped heartbeating
still has a query running.
"""

import ctypes
import functools
import os
import re
import socket
import struct
import sys
from uuid import UUID, uuid4

if sys.platform != "win32":
    import fcntl

_identity: tuple[int, UUID] | None = None


def process_identity() -> UUID:
    """One id per process; a forked child draws its own."""
    global _identity
    if _identity is None or _identity[0] != os.getpid():
        _identity = (os.getpid(), uuid4())
    return _identity[1]


def participant_tag(identity: UUID | str) -> str:
    """What `system.processes.http_user_agent` contains for that participant's queries."""
    return f"loom-participant/{UUID(str(identity)).hex}"


def client_name() -> str:
    """The `client_name` every ClickHouse client of this process is opened with."""
    return participant_tag(process_identity())


# host name | kernel boot id | container | pid namespace | pid | process start
# (clock ticks after boot) | Kubernetes namespace and pod name (POD_NAMESPACE,
# POD_NAME: the host name is the pod name cut to 63 characters; '' elsewhere).
# On macOS the boot id is the boot session's, the one pid namespace is `darwin` and
# the start is in Mach absolute time.
_proof: tuple[int, str] | None = None
# Docker mounts /etc/hostname from its container's directory; a Kubernetes container
# mounts its termination log from the pod's, under the container's name.
_CONTAINER = (
    re.compile(r"/containers/([0-9a-f]{64})/hostname "),
    re.compile(r"/pods/([0-9a-f-]{36})/containers/([^/ ]+)/"),
)


@functools.cache
def _darwin() -> ctypes.CDLL:
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    lib.proc_pid_rusage.restype = ctypes.c_int
    lib.sysctlbyname.argtypes = [
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.sysctlbyname.restype = ctypes.c_int
    return lib


def _start_ticks(pid: int | str, proc: str = "/proc") -> str:
    if sys.platform == "darwin":
        # rusage_info_v0 (96 bytes): ri_proc_start_abstime at offset 80. A pid reused
        # in one boot belongs to a later process, so its start differs.
        info = ctypes.create_string_buffer(96)
        target = os.getpid() if pid == "self" else int(pid)
        if _darwin().proc_pid_rusage(target, 0, info) != 0:
            raise OSError(ctypes.get_errno(), f"proc_pid_rusage({target})")
        return str(struct.unpack_from("=Q", info.raw, 80)[0])
    # The command name in parentheses is any bytes, up to the last ')'.
    with open(f"{proc}/{pid}/stat", encoding="ascii", errors="replace") as f:
        return f.read().rsplit(")", 1)[1].split()[19]


def _boot_and_pidns() -> tuple[str, str]:
    if sys.platform == "win32":
        # No PID namespace evidence. In particular os.kill(pid, 0) would terminate it.
        raise OSError("no process proof on Windows")
    if sys.platform == "darwin":
        boot = ctypes.create_string_buffer(64)
        size = ctypes.c_size_t(len(boot))
        name = b"kern.bootsessionuuid"
        if _darwin().sysctlbyname(name, boot, ctypes.byref(size), None, 0) != 0 or not boot.value:
            raise OSError(ctypes.get_errno(), "kern.bootsessionuuid")
        return boot.value.decode("ascii"), "darwin"
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
        boot = f.read().strip()
    return boot, str(os.stat("/proc/self/ns/pid").st_ino)


def _container() -> str:
    """This container's id, stable across its restarts; '' outside one, or where
    the mounts do not say."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            mounts = f.read()
    except OSError:
        return ""
    for pattern in _CONTAINER:
        found = pattern.search(mounts)
        if found:
            return "/".join(found.groups())
    return ""


def host_proof() -> str:
    """What lets a later process on this host prove this one stopped (`proves_stopped`);
    '' where neither /proc nor, on macOS, the kernel says."""
    global _proof
    if _proof is None or _proof[0] != os.getpid():
        try:
            boot, pidns = _boot_and_pidns()
            value = "|".join(
                (
                    socket.gethostname(),
                    boot,
                    _container(),
                    pidns,
                    str(os.getpid()),
                    _start_ticks("self"),
                    os.environ.get("POD_NAMESPACE", ""),
                    os.environ.get("POD_NAME", ""),
                )
            )
        except (OSError, IndexError):
            value = ""
        _proof = (os.getpid(), value)
    return _proof[1]


def proves_stopped(proof: str) -> bool:
    """Whether the process `proof` names has stopped (`stopped_evidence`)."""
    return stopped_evidence(proof) is not None


def stopped_evidence(proof: str) -> str | None:
    """Whether the process `proof` names has stopped, judged from this one, and how:
    None when nothing here proves it, '' when its own PID namespace does, and a
    `CENSUS` record when the host's does (`_census_record`).

    From its own PID namespace: same host name (not on macOS: its boot session id
    alone names the boot) and kernel boot, and its pid is free, runs a different
    birth, or is a single-thread zombie of that birth. Another namespace or API
    object proves nothing. Sharing a host name or container identity alone does
    not prove death; an uninspectable process is not proven stopped."""
    parts = proof.split("|")
    if len(parts) == 9:
        if parts[8] != LIFECYCLE:
            return None
        parts = parts[:8]
    if len(parts) not in (6, 7, 8):
        return None
    host, boot, container, pidns, pid, start = parts[:6]
    try:
        my_boot, my_pidns = _boot_and_pidns()
    except OSError:
        return None
    if boot != my_boot:
        return None
    if container and pidns != my_pidns:
        # A container's host name never matches the host's; the boot binds the proof.
        return _census_record(boot, pidns, start)
    # A Mac's host name follows its network (DHCP, a VPN's DNS, a `-2` after a clash);
    # its boot session id is drawn fresh at each boot, so it alone names this boot.
    if sys.platform != "darwin" and host != socket.gethostname():
        return None
    if pidns != my_pidns:
        return None  # namespace identity alone says nothing about old processes
    return "" if _pid_stopped(pid, start) else None


def _pid_stopped(pid: str, start: str) -> bool:
    """Only positive evidence: absence, a different birth, or a fully exited group.
    A pid this process may not inspect (hidepid, a permission error) proves nothing."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (OSError, ValueError):
        return False
    try:
        if _start_ticks(pid) != start:
            return True
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            stat = f.read().rsplit(")", 1)[1].split()
        # A zombie leader can still have live siblings. Bind all three fields to
        # one fresh record: only a single-thread zombie cannot resume this birth.
        return stat[19] == start and stat[0] == "Z" and stat[17] == "1"
    except (OSError, IndexError, ValueError):
        return False


# The exit of a container's whole run, proved from the host: a census of every
# process finds none in the run's recorded PID namespace or one nested under it.
CENSUS = "pidns-census-v1"
# The kernel's fixed inode number of the initial PID namespace (PROC_PID_INIT_INO).
# NS_GET_PARENT cannot tell it: it fails with EPERM on the caller's own namespace in
# any namespace, since that namespace's parent lies outside the caller's view.
_INITIAL_PIDNS = 0xEFFFFFFC
# <linux/nsfs.h> _IO(0xb7, 0x2): a new descriptor of a namespace's parent.
_NS_GET_PARENT = 0xB702


def _host_pidns(proc: str = "/proc") -> tuple[int, int] | None:
    """(st_dev, st_ino) of this process's PID namespace when it is the host's initial
    one and `proc` is a procfs of it that hides no process; None otherwise."""
    if sys.platform != "linux":
        return None
    try:
        own = os.stat(f"{proc}/self/ns/pid")
        # A procfs of another namespace has no `self` for this process, or another pid.
        if own.st_ino != _INITIAL_PIDNS or os.readlink(f"{proc}/self") != str(os.getpid()):
            return None
        with open(f"{proc}/self/mountinfo", encoding="utf-8") as f:
            mounts = f.read().splitlines()
    except OSError:
        return None
    for line in mounts:
        fields = line.split(" ")
        if len(fields) > 4 and fields[4] == proc and " - proc " in line:
            options = line.split(" - ", 1)[1].split(" ")[-1].split(",")
            # hidepid=2 (invisible) leaves another user's /proc/<pid> out of a listing.
            if any(
                o.startswith("hidepid=") and o not in ("hidepid=0", "hidepid=off") for o in options
            ):
                return None
    return own.st_dev, own.st_ino


def _nested_in(fd: int, target: tuple[int, int], known: dict[tuple[int, int], bool]) -> bool:
    """Whether the PID namespace open at `fd` is `target` or nested under it. Walks
    NS_GET_PARENT up to a namespace `known` already answers for (the root, first)."""
    walked: list[tuple[int, int]] = []
    opened: list[int] = []
    try:
        while True:
            st = os.fstat(fd)
            key = (st.st_dev, st.st_ino)
            if key in known:
                nested = known[key]
                break
            if key == target:
                nested = True
                break
            walked.append(key)
            fd = fcntl.ioctl(fd, _NS_GET_PARENT)
            opened.append(fd)
    finally:
        for parent in opened:
            os.close(parent)
    known.update(dict.fromkeys(walked, nested))
    return nested


def namespace_census(pidns: str, start: str, proc: str = "/proc") -> int | None:
    """How many processes a census of every `proc/<pid>` read when none runs in the
    run's PID namespace, recorded as number `pidns`, or in one nested under it; None
    when one may, when a process could not be read, or when this process cannot see
    the host's processes. A live namespace with that number is the run's unless its
    init started after `start`, the recorded process's start in clock ticks after
    this boot (the caller binds the boot).

    A process never leaves its PID namespace, and its children are born in it or
    under it. A namespace whose init exited takes no new process, and its init's
    `/proc` entry lasts until every process in or under the namespace exited (the
    kernel kills them and waits), so a pid read before or after a fork cannot hide
    the run. A frozen (paused) process stays in the namespace and refuses.

    The kernel gives a new namespace the lowest free inode number, so a container that
    replaces a removed one usually gets its PID namespace's number. A number names one
    live namespace at a time, and a namespace's init starts no later than any process
    in it: the processes of a live namespace whose init started after `start` are not
    the run's, whose namespace is gone (`_born_after`), when every process in or under
    it reads start times on this process's clock (`_on_this_clock`)."""
    root = _host_pidns(proc)
    if root is None or not pidns.isdecimal() or not start.isdecimal():
        return None
    target = (root[0], int(pidns))  # every namespace lives on the one nsfs device
    if target == root:
        return None  # the host's own namespace is never empty
    known = {root: False}
    found: list[str] = []  # the processes in or under the namespace numbered `pidns`
    inside: list[str] = []  # the processes in it itself
    count = 0
    try:
        entries = os.listdir(proc)
    except OSError:
        return None
    for name in entries:
        if not name.isdecimal():
            continue
        try:
            fd = os.open(f"{proc}/{name}/ns/pid", os.O_RDONLY | os.O_CLOEXEC)
        except (FileNotFoundError, ProcessLookupError):
            continue  # exited during the census
        except OSError:
            return None  # EACCES, an AppArmor denial: an unreadable process refuses
        try:
            if _nested_in(fd, target, known):
                found.append(name)
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) == target:
                    inside.append(name)
        except OSError:
            return None
        finally:
            os.close(fd)
        count += 1
    if found and not (_on_this_clock(found, proc) and _born_after(inside, target, start, proc)):
        return None
    return count


def _on_this_clock(found: list[str], proc: str) -> bool:
    """Whether every process of `found` that is left reads start times on this
    process's clock: the boot time shifted by its time namespace's boottime offset.
    The recorded start was read on the participant's clock, and a live participant
    is among them. A container runtime may give each container its own time
    namespace on the host's clock."""
    try:
        own = _boottime_offset(f"{proc}/self")
        if own is None:
            return True  # a kernel without time namespaces has one clock
        for pid in found:
            clock = _boottime_offset(f"{proc}/{pid}")
            if clock != own and (clock is not None or not _gone(pid, proc)):
                return False
    except (OSError, IndexError):
        return False
    return True


def _gone(pid: str, proc: str) -> bool:
    """Whether process `pid`, read with no time namespace, exited: it is gone, or its
    one thread is exiting. A leader that exits before its threads loses the time
    namespace while they run on."""
    try:
        with open(f"{proc}/{pid}/stat", encoding="ascii", errors="replace") as f:
            return f.read().rsplit(")", 1)[1].split()[17] == "1"
    except (FileNotFoundError, ProcessLookupError):
        return True


def _born_after(inside: list[str], target: tuple[int, int], start: str, proc: str) -> bool:
    """Whether the init of the live PID namespace `target`, found among the processes
    `inside` it, started after `start`, read on this process's clock. Not found or
    unreadable answers no."""
    try:
        own = _boottime_offset(f"{proc}/self")
    except OSError:
        return False
    for pid in inside:
        try:
            born = _start_ticks(pid, proc)
            if _innermost_pid(pid, proc) != "1":
                continue
            st = os.stat(f"{proc}/{pid}/ns/pid")
            return (
                (st.st_dev, st.st_ino) == target
                and _boottime_offset(f"{proc}/{pid}") == own
                and int(born) > int(start)
                # The same birth after the reads: the pid was not reused under them.
                and _start_ticks(pid, proc) == born
            )
        except (OSError, StopIteration, IndexError, ValueError):
            continue
    return False


def _innermost_pid(pid: str, proc: str = "/proc") -> str:
    """The pid process `pid` has in its own PID namespace: its last `NSpid` field."""
    with open(f"{proc}/{pid}/status", encoding="utf-8", errors="replace") as f:
        return next(line for line in f if line.startswith("NSpid:")).split()[-1]


def _boottime_offset(process: str) -> list[str] | None:
    """The boottime offset of the time namespace `process` runs in; None when it has
    none: it is exiting or exited (`_gone` tells which), or the kernel has no time
    namespaces. Raises when its children get another, whose offsets
    `timens_offsets` shows."""
    try:
        own = os.stat(f"{process}/ns/time").st_ino
        if os.stat(f"{process}/ns/time_for_children").st_ino != own:
            raise OSError(f"{process} starts its children in another time namespace")
        with open(f"{process}/timens_offsets", encoding="ascii") as f:
            return next(line for line in f if line.startswith("boottime ")).split()[1:]
    except (FileNotFoundError, ProcessLookupError, StopIteration):
        return None  # StopIteration: an exiting process's `timens_offsets` reads empty


def _census_record(boot: str, pidns: str, start: str) -> str | None:
    """The census result a retirement keeps next to its certificate."""
    count = namespace_census(pidns, start)
    if count is None:
        return None
    return "|".join((CENSUS, boot, pidns, str(count)))


LIFECYCLE = "cell-retirement-v1"


def certified(proof: str) -> str:
    """Preserve the exact captured identity and stamp the installed protocol."""
    parts = proof.split("|")
    if len(parts) == 9 and parts[8] == LIFECYCLE:
        parts = parts[:8]
    if len(parts) not in (6, 7, 8):
        raise ValueError("Unrecognized participant identity proof")
    parts += [""] * (8 - len(parts))
    if not all(parts[i] for i in (0, 1, 3, 4, 5)):
        raise ValueError("Incomplete participant identity proof")
    if not parts[4].isdecimal() or int(parts[4]) <= 0 or not parts[5].isdecimal():
        raise ValueError("Invalid participant process identity")
    return "|".join((*parts, LIFECYCLE))


def has_certificate(proof: str) -> bool:
    if len(proof.split("|")) != 9:
        return False
    try:
        return certified(proof) == proof
    except ValueError:
        return False


def participant_proof() -> str:
    """Advertise capability only in a composition with installed lifecycle guards."""
    from server.core.retirement import get_gate

    proof = host_proof()
    return certified(proof) if proof and get_gate().role else proof
