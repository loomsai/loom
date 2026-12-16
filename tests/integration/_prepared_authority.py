"""The ordinary paired authority initializer in its own process; prints the deployment id.

A test process may still hold another event loop's Postgres pool, which `server.core.pg`
refuses to share, so the initializer runs here, configured by the environment alone.
"""

from __future__ import annotations

import asyncio

from server import boot
from server.core import cell, pg
from server.core import ch as ch_core


async def _main() -> str:
    ch = ch_core.get_client()
    try:
        await ch.connect()
        await boot.start_postgres(ch)
        await boot.require_storage_authority(ch)
        return cell.deployment_id()
    finally:
        await pg.close_pool()
        await ch.disconnect()


if __name__ == "__main__":
    print(asyncio.run(_main()))
