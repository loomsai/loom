"""Instance transfers, for a platform admin: whole orgs exported from one deployment and
imported into another (`instance.*`, docs/operations/consolidation.md).

    t = await source.instance.wait((await source.client.instance.export({"orgs": ["acme"]}))["id"])
    await source.instance.download(t["id"], "acme.tar")
    up = await target.instance.wait((await target.instance.upload("acme.tar"))["id"])
    plan = await target.instance.wait(
        (await target.client.instance.import_({"bundle_id": up["id"]}))["id"]
    )
    # Review plan["result"]["plan"], then import with apply=True and
    # expect_plan=plan["result"]["digest"].
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from contextlib import nullcontext
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loom.agent import Agent

# The server takes a part of at most 4 MiB.
PART_BYTES = 4 * 1024 * 1024
# The statuses of a transfer that has not ended.
OPEN = frozenset({"receiving", "queued", "running"})


def _opened(target: str | os.PathLike[str] | IO[bytes], mode: str) -> Any:
    if isinstance(target, (str, os.PathLike)):
        return open(target, mode)  # closed by the caller's `with`
    return nullcontext(target)


class InstanceClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def upload(self, src: str | os.PathLike[str] | IO[bytes]) -> dict[str, Any]:
        """Send a bundle's tar in parts: the upload's transfer, queued for the server to
        check it against the tar's SHA-256. `loom instance export` writes a bundle
        directory; `tar -cf bundle.tar -C <bundle> .` makes its tar. A part that meets a
        server error or a cut connection is sent again, as for any idempotent op."""
        digest = hashlib.sha256()
        transfer: dict[str, Any] = {"id": ""}
        with _opened(src, "rb") as fh:
            chunk, seq = fh.read(PART_BYTES), 0
            if not chunk:
                raise ValueError("the bundle is empty")
            while chunk:
                digest.update(chunk)
                after = fh.read(PART_BYTES)
                body = {
                    "transfer_id": transfer["id"],
                    "seq": seq,
                    "data_b64": base64.b64encode(chunk).decode("ascii"),
                    "last": not after,
                    "sha256": "" if after else digest.hexdigest(),
                }
                transfer = await self._agent.call("instance.bundle.put_part", body)
                chunk, seq = after, seq + 1
        return transfer

    async def download(
        self, transfer_id: str, dest: str | os.PathLike[str] | IO[bytes]
    ) -> dict[str, Any]:
        """Write a stored bundle's tar to `dest`, checked against its SHA-256; the
        transfer. Refused (ValueError) unless the transfer is `ready`."""
        transfer = await self._agent.call("instance.transfer.get", {"transfer_id": transfer_id})
        if transfer["status"] != "ready":
            raise ValueError(f"transfer {transfer_id} is {transfer['status']}, not a stored bundle")
        digest = hashlib.sha256()
        with _opened(dest, "wb") as fh:
            for seq in range(int(transfer["parts"])):
                part = await self._agent.call(
                    "instance.bundle.get_part", {"transfer_id": transfer_id, "seq": seq}
                )
                data = base64.b64decode(part["data_b64"])
                digest.update(data)
                fh.write(data)
        if digest.hexdigest() != transfer["sha256"]:
            raise ValueError(
                f"the bundle of transfer {transfer_id} arrived damaged: download it again"
            )
        return transfer

    async def wait(
        self, transfer_id: str, *, poll_s: float = 2.0, timeout_s: float | None = None
    ) -> dict[str, Any]:
        """The transfer once it ends (`ready`, `expired`, `done` or `failed`); raises
        TimeoutError past `timeout_s`, after which waiting again is safe, and NotFound
        for a deleted transfer."""

        async def ended() -> dict[str, Any]:
            while True:
                t = await self._agent.call("instance.transfer.get", {"transfer_id": transfer_id})
                if t["status"] not in OPEN:
                    return t
                await asyncio.sleep(poll_s)

        return await asyncio.wait_for(ended(), timeout_s)
