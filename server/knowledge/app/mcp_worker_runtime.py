"""Start and stop the process-owned directory for provisioned source workers."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from server.core import pg
from server.knowledge.app.mcp_worker_pg_directory import live_directory
from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory
from server.knowledge.app.mcp_worker_route_config import load_worker_routes
from server.knowledge.app.mcp_worker_routes import WorkerRoutes, open_worker_routes

_directory: LiveSourceDirectory | None = None
_routes: WorkerRoutes | None = None
log = logging.getLogger(__name__)


# The runtime starts only under the Postgres authority, which is fixed for the process.
def current_directory() -> LiveSourceDirectory | None:
    return _directory


def current_routes() -> WorkerRoutes | None:
    """The provisioned profiles worker setup reads and approves within."""
    return _routes


@asynccontextmanager
async def source_worker_runtime(path: str) -> AsyncIterator[None]:
    global _directory, _routes
    if not path or not pg.enabled():
        if path:
            # Live reads need the Postgres authority; without it every one answers
            # unavailable, so say why once rather than ignore the file silently.
            log.warning(
                "source worker routes file is set but LOOM_STORAGE_AUTHORITY is not "
                "postgres; live source reads and worker setup are unavailable"
            )
        yield
        return
    async with open_worker_routes(load_worker_routes(Path(path))) as routes:
        if _directory is not None:
            raise RuntimeError("source worker directory already running")
        _directory = live_directory(routes)
        _routes = routes
        try:
            yield
        finally:
            _directory = None
            _routes = None
