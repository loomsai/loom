"""Restore a stopped cell's metadata from its permanent directory placement snapshot."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections.abc import Awaitable, Coroutine
from typing import Any

import httpx

from server.cli import cell as cell_cli
from server.cli import cell_attach_pg as apg
from server.cli import cell_control
from server.cli import cell_restore_pg as local
from server.cli._ch import OrgNotHeld, check_org_free, connect_verified, disconnect, writes
from server.core import cell, cell_identity, pg, retirement
from server.core.background import retrieve_task
from server.router import directory
from server.router import restore as protocol
from server.settings import settings

NotRestored = local.NotRestored


class RefusedAfterClaim(ValueError):
    """A definite refusal after the claim answered, the router's or a repair's: batches may
    have committed, so the same command reruns once the cause is fixed."""


class Budget:
    """One session owner reserves time for public close before cancelling work.

    Unlike cell_control.Owner's per-phase allowances, one --wait deadline bounds the whole
    repair: the number of directory pages it reads, copies and re-validates is not known
    in advance, so every call spends from that deadline, calls nest, and a changed
    snapshot keeps the session.
    """

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds
        self.reserve = min(1.0, seconds / 4)
        self.conn: Any = None
        self.closed = False
        self._owner = cell_control.Owner()  # closes the session by the same deadline

    def left(self, *, cleanup: bool = False) -> float:
        return max(0.0, self.end - time.monotonic() - (0 if cleanup else self.reserve))

    async def call[T](self, work: Awaitable[T], *, cleanup: bool = False) -> T:
        task = asyncio.create_task(cell_control.captured(lambda: _admitted(work, cleanup)))
        task.add_done_callback(retrieve_task)
        try:
            done, _ = await asyncio.wait({task}, timeout=self.left(cleanup=cleanup))
            if not done:
                raise TimeoutError("cell restore reached --wait")
            result = task.result()
            if isinstance(result, cell_control.Fatal):
                raise cell_control.ForwardFatal(result)
            return result
        except protocol.SnapshotChanged:
            # Count-only directory growth restarts enumeration on the same session.
            raise
        except BaseException:
            try:
                await self.close()
            except BaseException:  # noqa: BLE001 — preserve the operation failure/cancellation.
                pass
            if not task.done():
                task.cancel()
            try:
                await asyncio.wait({task}, timeout=self.left(cleanup=True))
            except BaseException:  # noqa: BLE001 — preserve the first cancellation.
                pass
            raise

    async def close(self) -> None:
        self.closed = True
        self._owner.conn = self.conn
        await self._owner.close(end=self.end)


async def _admitted[T](work: Awaitable[T], cleanup: bool) -> T:
    """Work enters through the retirement gate, as cell control does; cleanup always runs."""
    if cleanup:
        return await work
    try:
        async with retirement.get_gate().admit():
            return await work
    finally:
        if isinstance(work, Coroutine):
            work.close()  # a refused admission never started the work


def _refusal(status: int, answer: Any) -> ValueError:
    """The router's own refusal names its error and code; any other answer is unknown."""
    if status == 404 and isinstance(answer, dict) and answer.get("code") != "NO_SUCH_CELL":
        return NotRestored("a router replica is not upgraded: it does not answer restore-read")
    if (
        status in cell_cli.OPERATOR_REFUSALS
        and isinstance(answer, dict)
        and isinstance(answer.get("error"), str)
        and (status != 503 or isinstance(answer.get("code"), str))
    ):
        code = f" {answer['code']}" if isinstance(answer.get("code"), str) else ""
        if status == 503:
            return NotRestored(
                f"the directory is unavailable for restore-read ({status}{code}): {answer['error']}"
            )
        return NotRestored(f"the router refused restore-read ({status}{code}): {answer['error']}")
    return ValueError(f"the router did not answer restore-read ({status})")


def _args_problem(args: argparse.Namespace) -> str:
    if not cell_identity.is_cell_name(args.cell) or args.cell != settings.cell:
        return "--cell must name this configuration's LOOM_CELL"
    if not pg.enabled() or not settings.pg_dsn:
        return "restore needs Postgres authority and this cell's LOOM_PG_DSN"
    if not math.isfinite(args.wait) or args.wait <= 0:
        return "--wait must be finite and positive"
    return ""


async def _page(
    router: httpx.URL,
    name: str,
    deployment: str,
    after: str | None,
    previous: dict[str, Any] | None,
    seconds: float,
) -> dict[str, Any]:
    url = cell_cli.at(router, f"/cells/v1/operator/cells/{name}/restore-read")
    body = {
        "deployment_id": deployment,
        "after": after,
        "expected_sha256": protocol.digest(previous) if previous is not None else None,
    }
    timeout = httpx.Timeout(max(0.01, min(seconds, directory.RESTORE_READ_MAX_S + 10)), connect=5)
    async with httpx.AsyncClient(trust_env=router.scheme == "https", timeout=timeout) as client:
        async with client.stream(
            "POST",
            url,
            json=body,
            headers={"Authorization": f"Bearer {settings.router_operator_token}"},
        ) as response:
            raw = bytearray()
            async for part in response.aiter_bytes():
                raw.extend(part)
                if len(raw) > protocol.MAX_RESPONSE_BYTES:
                    raise ValueError("restore response exceeds its byte bound")
            try:
                answer = json.loads(raw)
            except ValueError:  # a gateway's page, not the router's answer
                raise _refusal(response.status_code, None) from None
            if (
                response.status_code == 409
                and isinstance(answer, dict)
                and set(answer) == {"descriptor", "sha256"}
            ):
                protocol.validate_descriptor(answer["descriptor"])
                if protocol.digest(answer["descriptor"]) != answer["sha256"] or previous is None:
                    raise ValueError("restore changed-descriptor answer is invalid")
                try:
                    protocol.compare(previous, answer["descriptor"])
                except protocol.SnapshotChanged:
                    raise
                except ValueError as error:
                    # The router's verified answer: a definite refusal, not an unknown outcome.
                    raise NotRestored(str(error)) from None
                raise ValueError("the router refused an unchanged restore snapshot")
            if response.status_code != 200:
                raise _refusal(response.status_code, answer)
            protocol.validate_page(answer, after=after, previous=previous)
            return dict(answer)


async def _migrate(conn: Any, seconds: float) -> None:
    from server.core.schema import pg_migrate

    # Migration statements get the --wait left when migration starts, and the server cancels
    # the running one once the session closes at the deadline, so none outlives the restore.
    # Postgres takes at most 2**31 - 1 ms; a longer --wait is that bound.
    await conn.execute(f"SET statement_timeout = {min(max(1, int(seconds * 1000)), 2**31 - 1)}")
    await conn.execute("SET client_connection_check_interval = '1s'")
    try:
        await pg_migrate.migrate_borrowed(conn)
    except pg_migrate.MigrationDrift as error:
        # The restored ledger disagrees with this build; every rerun meets it again.
        raise NotRestored(str(error)) from None
    await conn.execute("RESET statement_timeout")
    await conn.execute("RESET client_connection_check_interval")
    if not await local.schema_current(conn):
        raise ValueError("Postgres migrations remain pending")
    await local.transaction(conn, local.nothing)


class Restore:
    def __init__(self, args: argparse.Namespace, router: httpx.URL, budget: Budget):
        self.args, self.router, self.budget = args, router, budget
        self.conn: Any = None
        self.recorded: dict[str, Any] = {}
        self.inserted = 0
        self.claimed: dict[str, Any] | None = None
        self.claim_sent = False

    async def page(self, after: str | None, previous: dict[str, Any] | None) -> dict[str, Any]:
        return await self.budget.call(
            _page(
                self.router,
                self.args.cell,
                self.recorded["deployment_id"],
                after,
                previous,
                self.budget.left(),
            )
        )

    async def operator(self, path: str = "", body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.claim_sent = self.claim_sent or path == "/claim"
        try:
            return await cell_control.request(
                self.router,
                self.args.cell,
                None,
                path,
                body,
                method="GET" if body is None else "POST",
            )
        except cell_control.RouterRefused as error:
            raise NotRestored(str(error)) from None

    async def control(self, descriptor: dict[str, Any], *, claim: bool = False) -> None:
        await cell_control.check_lock(self.conn)
        row = await self.operator()
        # The router's own row, or this cell's stores, refusing: definite, as on a page.
        try:
            cell_control.preconditions(row)
        except cell_control.Refused as error:
            raise NotRestored(str(error)) from None
        overlap = {name for name in directory.CONTROL_FIELDS if name in descriptor}
        if protocol.encode({k: row[k] for k in overlap}) != protocol.encode(
            {k: descriptor[k] for k in overlap}
        ):
            # A mismatch between the router's own answers is a definite refusal, as on a page.
            raise NotRestored("restore registration or fingerprints changed")
        try:
            await cell_control.paired(self.conn, row)
        except cell_control.Refused as error:
            raise NotRestored(str(error)) from None
        if claim:
            self.claimed = await cell_control.claim(self.conn, self.operator, row)
        elif self.claimed is None or protocol.encode(
            cell_control.preconditions(row)
        ) != protocol.encode(cell_control.preconditions(self.claimed)):
            # The router's fresh row against its own claim answer: definite too.
            raise NotRestored("restore control generation or registration changed")
        await cell_control.check_lock(self.conn)

    def _bind(self, conn: Any) -> bool:
        self.conn = conn
        self.budget.conn = self.conn
        return not self.budget.closed

    async def open(self) -> None:
        if self.conn is not None or self.budget.closed:
            raise cell_control.refused("a restore attempt cannot open another session")
        try:
            await pg.connect_dedicated(
                statement_timeout_ms=settings.pg_statement_timeout_ms, bind=self._bind
            )
        except BaseException:
            # A raw connection the driver returns after the wait ended is bound only now,
            # after Budget.call's own close ran; close it here too.
            try:
                await self.budget.close()
            except BaseException:  # noqa: BLE001 — cleanup preserves the opening failure.
                pass
            raise

    async def check_stores(self) -> None:
        async def read_state() -> tuple[str, str]:
            # Capture native fatal exceptions before the policy's wait_for task sees them.
            return await self.budget.call(cell.read_state_if_present(self.conn))

        try:
            await check_org_free(writes("restores this cell's metadata"), state_reader=read_state)
        except OrgNotHeld as error:
            # Convert the policy's SystemExit inside the captured operation.
            raise ValueError(str(error)) from error

    async def run(self, ch: Any) -> dict[str, Any]:
        from server.cli import cell_restore_stores as stores

        try:
            await self.budget.call(self.open())
            await self.budget.call(self.check_stores())
            refusals = await self.budget.call(apg.direct_refusals(self.conn, "restore"))
            refusals += await self.budget.call(apg.encoding_refusals(self.conn))
            if refusals:
                raise ValueError("; ".join(r.reason for r in refusals))
            await self.budget.call(apg.take_lock(self.conn, "restore"))
            self.recorded = await self.budget.call(stores.identity(ch, self.conn))
            await self.budget.call(stores.stopped_and_schema(ch))
            first = await self.page(None, None)
            stores.check_descriptor(first["descriptor"], self.recorded)
            await self.budget.call(local.checked(self.conn, first["descriptor"], self.recorded))
            await self.budget.call(self.control(first["descriptor"], claim=True))
            await self.budget.call(_migrate(self.conn, self.budget.left()))
            await self.budget.call(cell_control.check_lock(self.conn))
            await self.budget.call(stores.nonces(ch, self.conn))
            return await self.finish(first)
        except NotRestored as error:
            if self.claimed is None:
                raise
            raise RefusedAfterClaim(str(error)) from error
        except Exception as error:
            if self.claim_sent:
                raise
            # Nothing before the claim request changes cell metadata; restore-read commits only
            # its audit row.
            raise NotRestored(str(error)) from error
        finally:
            failed = sys.exc_info()[0] is not None
            try:
                await self.budget.close()
            except BaseException:  # cleanup keeps the operation's own failure
                if not failed:
                    raise

    async def finish(self, first: dict[str, Any]) -> dict[str, Any]:
        from server.cli import cell_restore_stores as stores
        from server.cli.cell_restore_triggers import repair

        while True:
            try:
                descriptor = first["descriptor"]
                await self.copy(first)
                extra = await self.compare(descriptor)
                rows = await self.budget.call(local.state(self.conn, descriptor, self.recorded))
                await self.budget.call(repair(self.conn, descriptor))
                verified = await self.budget.call(local.state(self.conn, descriptor, self.recorded))
                if rows != verified:
                    raise ValueError("cell rows changed during trigger repair")
                await self.page(None, descriptor)
                await self.budget.call(self.control(descriptor))
                await self.budget.call(local.checked(self.conn, descriptor, self.recorded))
                if await self.budget.call(local.read_rows(self.conn)) != verified:
                    raise ValueError("cell rows changed after the final directory acknowledgement")
                return {
                    "cell": self.args.cell,
                    "snapshot_orgs": descriptor["placed"],
                    "inserted_tenancy": self.inserted,
                    "retained_local_only": extra,
                    "mode": rows["mode"],
                    "prepare_required": rows["own"] is None,
                    "configuration_recovery_required": stores.configuration_recovery_required(
                        rows["own"], self.recorded["deployment_id"]
                    ),
                    "resume_attach": local.resume_attach(descriptor),
                }
            except protocol.SnapshotChanged:
                first = await self.page(None, None)
                # A verified page that names another configuration or identity is a definite
                # refusal, as the same change on a 409 page is; passing proves the identity
                # that check_descriptor accepted unchanged.
                try:
                    protocol.compare(descriptor, first["descriptor"])
                except protocol.SnapshotChanged:
                    pass
                except ValueError as error:
                    raise NotRestored(str(error)) from None
                await self.budget.call(self.control(first["descriptor"]))

    async def copy(self, first: dict[str, Any]) -> None:
        answer, count = first, 0
        descriptor = first["descriptor"]
        while True:
            self.inserted += await self.budget.call(
                local.tenancy(self.conn, descriptor, self.recorded, answer["orgs"])
            )
            count += len(answer["orgs"])
            if answer["done"]:
                if count != descriptor["placed"]:
                    raise ValueError("the completed traversal differs from the placement count")
                return
            answer = await self.page(answer["next"], descriptor)

    async def compare(self, descriptor: dict[str, Any]) -> int:
        held = local.LocalTenancy(self.conn)
        after = None
        count = 0
        while True:
            answer = await self.page(after, descriptor)
            await self.budget.call(held.compare(answer["orgs"], descriptor, last=answer["done"]))
            count += len(answer["orgs"])
            if answer["done"]:
                if count != descriptor["placed"]:
                    raise ValueError("the validation traversal differs from the placement count")
                return held.extra
            after = answer["next"]


_NOT_RESTORED = (
    "the cell is not restored and must not start; fix the cause and run the same command again"
)
_PARTLY_RESTORED = (
    "metadata may be partly restored; "
    "fix the cause and run the same command again before starting the cell"
)
_UNKNOWN = "the outcome is unknown; run the same command again before starting the cell"


def _failed(error: BaseException, outcome: str) -> int:
    """The cause exactly as raised, then restore's own outcome and next step on its own line."""
    print(f"loom cell restore: {error}", file=sys.stderr)
    print(f"loom cell restore: {outcome}", file=sys.stderr)
    return 1


# Feed reads of the sync worker's load; each reads up to FEED_PAGES pages.
_LOAD_ROUNDS = 100  # not a setting: a bound on one restore's reads, not on serving


async def _load_orgs(cell_name: str) -> bool:
    """Read the router's org feed to its end into the restored `loom.orgs`, as the sync
    worker does (docs/architecture/cells.md, "Restoring a cell"); False when it did not."""
    from server.identity.workers import org_directory_sync

    if not settings.cell_router_token:
        return False
    try:
        for _ in range(_LOAD_ROUNDS):
            _, ended = await org_directory_sync.read_feed(cell_name)
            if ended:
                return True
    except Exception as e:  # noqa: BLE001 — the restore is done; only the early load failed
        print(f"loom cell restore: the org feed was not read: {e}", file=sys.stderr)
    return False


def cmd_restore(args: argparse.Namespace) -> int:
    if reason := _args_problem(args):
        print(f"loom cell restore: {reason}", file=sys.stderr)
        return 2
    router = cell_cli.operator_router(args)
    if isinstance(router, str):
        print(f"loom cell restore: {router}", file=sys.stderr)
        return 2

    async def run() -> dict[str, Any]:
        from server.core.ch import get_client

        budget = Budget(args.wait)
        ch = get_client()
        try:
            try:
                await budget.call(connect_verified(ch))
            except Exception as error:  # no cell metadata changes before the claim
                raise NotRestored(str(error)) from error
            result = await Restore(args, router, budget).run(ch)
            try:
                result["org_rows_loaded"] = await budget.call(_load_orgs(args.cell))
            except TimeoutError:  # --wait ran out after the restore finished
                result["org_rows_loaded"] = False
            return result
        finally:
            failed = sys.exc_info()[0] is not None
            try:
                await budget.call(disconnect(ch), cleanup=True)
            except BaseException:  # cleanup keeps the operation's own failure
                if not failed:
                    raise

    try:
        try:
            result = asyncio.run(run())
        except cell_control.ForwardFatal as interrupted:
            raise interrupted.fatal.error from None
    except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as error:
        # A native exit carries its own text; print it before the outcome, as for a failure.
        if isinstance(error, SystemExit) and isinstance(error.code, str):
            print(f"loom cell restore: {error.code}", file=sys.stderr)
            error.code = 1  # printed once here; the interpreter would print it again
        print(f"loom cell restore: {_UNKNOWN}", file=sys.stderr)
        raise
    except RefusedAfterClaim as error:
        return _failed(error, _PARTLY_RESTORED)
    except NotRestored as error:
        return _failed(error, _NOT_RESTORED)
    except Exception as error:  # noqa: BLE001 — an incomplete repair must name its idempotent retry
        return _failed(error, _UNKNOWN)
    if result["configuration_recovery_required"]:
        print(
            "loom cell restore: retained own does not accept this configuration; "
            "restore a matching configuration or follow the cell configuration update "
            "procedure before starting processes",
            file=sys.stderr,
        )
    if not result["org_rows_loaded"]:
        hint = "" if settings.cell_router_token else " (it needs LOOM_CELL_ROUTER_TOKEN)"
        print(
            f"loom cell restore: the org registry was not loaded{hint}; until its sync "
            "worker reads the router's feed, the cell may serve an org suspended or deleted "
            "since the backup",
            file=sys.stderr,
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def add_restore_parser(csub: Any) -> None:
    parser = csub.add_parser(
        "restore", help="Repair a stopped cell's metadata before reconciliation."
    )
    parser.add_argument("--cell", required=True, help="This cell's name (LOOM_CELL)")
    parser.add_argument("--router", help="The router's URL (default: LOOM_CELL_ROUTER_URL)")
    parser.add_argument(
        "--wait", type=float, default=300, help="Total repair deadline in seconds (default: 300)"
    )
    parser.set_defaults(func=cmd_restore)
