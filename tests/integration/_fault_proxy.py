"""A TCP proxy that injects faults between Loom's ClickHouse client and the server."""

from __future__ import annotations

import asyncio


class FaultProxy:
    """TCP relay 127.0.0.1:<port> → upstream. `mode`: `pass` relays;
    `drop_response` relays the request, then closes the client side the
    moment the first response byte arrives (once, then back to `pass`);
    `stall` relays the request and never relays the response; `hold` relays the
    request and holds the first response for `hold_s` seconds (once, then back
    to `pass`), setting `held` when the hold starts; `cut` closes the client
    side when a request arrives, before the server sees it. With `match` set,
    `drop_response`, `hold` and `cut` act only on a request whose bytes hold
    it, and relay every other."""

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.mode = "pass"
        self.drops = 0
        self.stalled = 0
        self.cuts = 0
        self.match = b""
        self.hold_s = 0.0
        self.held = asyncio.Event()
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._stalls: list[asyncio.Event] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for ev in self._stalls:
            ev.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        try:
            ur, uw = await asyncio.open_connection(*self.upstream)
        except OSError:
            cw.close()
            return
        # Whether the request in flight on this connection is one the fault acts on.
        hit = False

        async def c2u() -> None:
            nonlocal hit
            try:
                while True:
                    data = await cr.read(65536)
                    if not data:
                        break
                    hit = not self.match or self.match in data or hit
                    if self.mode == "cut" and hit:
                        self.cuts += 1
                        cw.transport.abort()
                        return
                    uw.write(data)
                    await uw.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                try:
                    uw.write_eof()
                except Exception:  # noqa: BLE001 — peer may be gone
                    pass

        async def u2c() -> None:
            nonlocal hit
            try:
                while True:
                    data = await ur.read(65536)
                    if not data:
                        break
                    acts, hit = hit, False
                    if self.mode == "drop_response" and acts:
                        self.mode = "pass"
                        self.drops += 1
                        cw.transport.abort()  # RST: the client sees a peer close
                        return
                    if self.mode == "stall":
                        self.stalled += 1
                        ev = asyncio.Event()
                        self._stalls.append(ev)
                        await ev.wait()  # hold the response until told otherwise
                        return
                    if self.mode == "hold" and acts:
                        self.mode = "pass"
                        self.held.set()
                        await asyncio.sleep(self.hold_s)
                    cw.write(data)
                    await cw.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass

        t1 = asyncio.create_task(c2u())
        t2 = asyncio.create_task(u2c())
        try:
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (t1, t2):
                t.cancel()
            for w in (cw, uw):
                try:
                    w.close()
                except Exception:  # noqa: BLE001 — the socket may be closed already
                    pass
