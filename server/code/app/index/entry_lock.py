"""Per-entry exclusion for the compiler-tier passes.

A full re-index (code_scip_full, `loom code scip-full`) and a delta pass
(code_scip_delta, `loom code scip-delta`, `run_python_delta.sh`) all move one
entry's checkout and write its watermarks, so two of them must never work on the
same entry at once. Different entries are independent and may run side by side.
The Python entry points take the lock themselves; a harness run by hand goes
under `loom code entry-lock --org ORG --namespace NS -- <command>`.

Two locks, taken in this order:

- The host's: a lock file per entry, `<code_scip_lock_dir>/scip.<org>.<namespace>.lock`
  (both names percent-encoded, dots included, so the name is unambiguous), a
  whole-file `flock(2)`, which keeps one host's passes apart. The kernel drops
  it when the holder exits.
- The deployment's: the lease `scip_entry:<org>/<namespace>` (`server.core.leases`),
  so two hosts never run one entry at once. It is renewed while held and expires
  `entry_lease_ttl_s()` after its holder dies. When it cannot be taken (ClickHouse or
  Keeper unreachable) the pass fails: the host's file alone excludes nothing on
  another host.

A holder counts the lease lost half the TTL after its last renewal, a pause included,
before another host can take it over; the block is then cancelled and `EntryLockLost`
raised. Every publishing write of a pass calls `check_held()` first, so a pass that lost
its lease writes nothing more, even before the cancellation reaches it: inside the block
every write of the code store checks it before each attempt the ClickHouse client sends,
a retry's included (`server.code.store.index.base.write_fence`), and a pass checks it
before a compound write; the `entry-lock` wrapper kills its command's process group. No
write carries a fencing token: an attempt already sent lands, and has the other half of
the TTL to do so, at least one and a half times the write timeout (`entry_lease_ttl_s`).
The wrapper hands its command the lease's holder (`HOLDER_ENV`); an upload that names it
(`code.scip_ingest`'s `entry_lease_holder`) is refused once another holder has the
entry, so a batch completes only while its pass held the lease.

In Postgres mode the other code passes hold an entry's lease the same way,
without the host's file (`pass_lease`, `fenced`): the Python, TypeScript and Go tiers
take `code_tier:<tier>:<org>/<namespace>`, the PR history pass
`code_pr_history:<org>/<namespace>`, and the ingest pass the lease `code.refresh` takes,
`code_refresh:<org>/<namespace>`.

`python -m server.cli code scip-lock-path --org ORG --namespace NS` prints the
file's path.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from urllib.parse import quote

from server.code.app.index.repo_modes import prepare_lock_file
from server.code.store.index.base import write_fence
from server.core import leases
from server.core.file_lock import lock_exclusive
from server.settings import settings

# The shortest TTL of an entry lease (`entry_lease_ttl_s`).
_MIN_LEASE_TTL_S = 180.0  # not a setting: the lease takeover protocol between replicas
# The environment variable the `entry-lock` wrapper hands its command the holder in.
HOLDER_ENV = "LOOM_ENTRY_LEASE_HOLDER"
# How often a waiting pass retries the host's lock file.
_POLL_S = 1.0


def entry_lease_ttl_s() -> float:
    """How long after its last renewal a dead holder's entry lease is taken over: three
    times the write timeout (`ch_timeout_write_s`), 180 s at least. The holder counts the
    lease lost at half of that, and a fenced write checks it before each attempt, a
    retry's included, so an attempt sent just before has the other half, one and a half
    times the write timeout, to land before a takeover. A write timeout of 0 sets no bound
    for any TTL to outlast; the TTL is then 180 s."""
    return max(_MIN_LEASE_TTL_S, 3 * float(settings.ch_timeout_write_s))


class EntryLockHeld(Exception):
    """Another pass holds this entry's lock (non-blocking mode only)."""

    def __init__(self, org: str, namespace: str, path: Path | str) -> None:
        super().__init__(f"{org}/{namespace}: entry lock held ({path})")
        self.org = org
        self.namespace = namespace
        self.path = path


class EntryLockUnavailable(Exception):
    """The deployment-wide lock could not be taken (ClickHouse or Keeper
    unreachable, a refused statement): not known to be held, so the pass is an
    error, not a skip, and does not run."""


class EntryLockLost(Exception):
    """The entry's lease was lost while the pass held it: another host may
    run this entry now, so this pass writes nothing further."""


def lease_lost() -> bool:
    """The enclosing fenced block's lease was lost (False outside one)."""
    lease = _current.get()
    return lease is not None and not lease.held


def current_holder() -> str:
    """The holder of the enclosing fenced block's lease ('' outside one)."""
    lease = _current.get()
    return lease.holder if lease is not None else ""


def check_held() -> None:
    """Raise `EntryLockLost` when the entry lease of the enclosing fenced block
    (`entry_lock`, `pass_lease`, `fenced`) was lost. No store call; outside a block,
    nothing."""
    if lease_lost():
        raise EntryLockLost("entry lease lost")


def _part(name: str) -> str:
    return quote(name, safe="").replace(".", "%2E")


def entry_lock_path(org: str, namespace: str) -> Path:
    """The lock file for one configured entry (relative settings resolve
    against the working directory, as the checkout paths do)."""
    return Path(settings.code_scip_lock_dir) / f"scip.{_part(org)}.{_part(namespace)}.lock"


def entry_lease_name(org: str, namespace: str) -> str:
    return f"scip_entry:{_part(org)}/{_part(namespace)}"


async def _acquire(path: Path, *, wait: bool) -> int | None:
    """Open and lock `path`; the fd, or None when non-blocking and held. A wait
    polls, so a cancelled one holds nothing."""
    mode = await asyncio.to_thread(prepare_lock_file, str(path))
    fd = os.open(path, os.O_RDWR | os.O_CREAT, mode)
    try:
        while True:
            try:
                lock_exclusive(fd)
                return fd
            except BlockingIOError:
                if not wait:
                    os.close(fd)
                    return None
                await asyncio.sleep(_POLL_S)
    except BaseException:
        os.close(fd)
        raise


# The lease of the fenced block the current task is in (`fenced`).
_current: contextvars.ContextVar[leases.Lease | None] = contextvars.ContextVar(
    "loom_entry_lease", default=None
)


async def _take_lease(org: str, namespace: str, *, wait: bool, name: str = "") -> leases.Lease:
    """The entry's deployment-wide lease (`name`, by default its `scip_entry:` lease).
    `EntryLockHeld` when another process holds it, `EntryLockUnavailable` when it could
    not be taken."""
    name = name or entry_lease_name(org, namespace)
    try:
        lease = await leases.take(
            name,
            ttl_s=entry_lease_ttl_s(),
            wait_s=settings.code_entry_lock_wait_s if wait else 0.0,
            poll_s=2.0,
            poll_max_s=30.0,
        )
    except leases.LeaseUnavailable as e:
        raise EntryLockUnavailable(f"entry lease {name}: {e.__cause__ or e}") from e
    if lease is None:
        raise EntryLockHeld(org, namespace, name)
    return lease


@contextlib.contextmanager
def fenced(lease: leases.Lease | None) -> Iterator[None]:
    """Run the block with `check_held()` checking `lease`, before every write of the code
    store included; None fences nothing."""
    if lease is None:
        yield
        return
    token = _current.set(lease)
    fence = write_fence.set(check_held)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):  # reset from another context
            write_fence.reset(fence)
        with contextlib.suppress(ValueError):
            _current.reset(token)


# The entry leases the running pass holds, by (org, namespace) (`fencing`).
_held: contextvars.ContextVar[Mapping[tuple[str, str], leases.Lease] | None] = (
    contextvars.ContextVar("loom_held_entry_leases", default=None)
)


@contextlib.contextmanager
def fencing(held: Mapping[tuple[str, str], leases.Lease]) -> Iterator[None]:
    """Run the block with `entry_fenced` fencing each entry `held` names by its lease: for
    a pass that holds the leases of many entries and runs their units in turn."""
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)


def entry_fenced(org: str, namespace: str) -> contextlib.AbstractContextManager[None]:
    """`fenced` by the entry's lease the enclosing `fencing` holds; nothing without one."""
    held = _held.get()
    return fenced(held.get((org, namespace)) if held else None)


@contextlib.asynccontextmanager
async def _holding(lease: leases.Lease) -> AsyncIterator[None]:
    """Hold `lease` renewed and fenced for the block, released after; `EntryLockLost` once
    it is lost."""
    try:
        async with lease.renewed():
            with fenced(lease):
                yield
    except leases.LeaseLost as e:
        raise EntryLockLost(f"entry lease {lease.name} lost") from e


@contextlib.asynccontextmanager
async def pass_lease(kind: str, org: str, namespace: str) -> AsyncIterator[None]:
    """Hold the entry's `<kind>:<org>/<namespace>` lease for the block, renewed and fencing
    the code store's writes: without waiting and without the host's file, `EntryLockHeld`
    at once when another process holds it."""
    name = f"{kind}:{_part(org)}/{_part(namespace)}"
    lease = await _take_lease(org, namespace, wait=False, name=name)
    async with _holding(lease):
        yield


@contextlib.asynccontextmanager
async def entry_lock(org: str, namespace: str, *, wait: bool) -> AsyncIterator[Path]:
    """Hold the entry's lock for the block.

    `wait=False` raises `EntryLockHeld` at once when another pass holds it;
    `wait=True` waits until it is free.
    """
    path = entry_lock_path(org, namespace)
    fd = await _acquire(path, wait=wait)
    if fd is None:
        raise EntryLockHeld(org, namespace, path)
    try:
        lease = await _take_lease(org, namespace, wait=wait)
        async with _holding(lease):
            yield path
    finally:
        os.close(fd)  # closing the only fd releases the flock
