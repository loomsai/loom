"""A KV v2 secret mount over `httpx.MockTransport`: versions, check-and-set over a live
or a removed version, the metadata delete, and a switch that fails the next request."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

MOUNT = "worker-connections"
MOUNT_TOKEN = "synthetic-mount-token"
_DELETED = "2000-01-01T00:00:00.000000000Z"


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


def _reply(status: int, payload: dict[str, Any] | None = None) -> httpx.Response:
    """A streamed reply, as a server sends it; a redirect names another host."""
    body = b"" if payload is None else json.dumps(payload).encode()
    headers = {"Location": "https://other.example/v1/elsewhere"} if 300 <= status < 400 else {}
    return httpx.Response(status, headers=headers, stream=_Body(body))


@dataclass
class _Version:
    data: bytes
    deleted: bool = False
    destroyed: bool = False


@dataclass
class ScriptedMount:
    mount: str = MOUNT
    token: str = MOUNT_TOKEN
    paths: dict[str, list[_Version]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    # Called with the path after each read is answered: what another writer does
    # between a client's read and its write.
    after_read: Callable[[str], object] | None = None
    # Answer 200 for a deleted or destroyed version, with its metadata: what a worker
    # whose clock is ahead of the mount's reads under automatic version deletion.
    serves_removed: bool = False
    # The body of the 404 for a path that holds no version, when it is not the mount's own.
    not_found: bytes | None = None
    _failure: int | None = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def fail_next(self, status: int = 503) -> None:
        """The next request is answered `status` and changes nothing."""
        self._failure = status

    def seed(self, path: str, data: dict[str, Any]) -> int:
        """Write a version as an operator would, with no check-and-set; its number."""
        versions = self.paths.setdefault(path, [])
        versions.append(_Version(json.dumps(data).encode()))
        return len(versions)

    def stored(self, path: str) -> bytes | None:
        """The bytes of the path's current version, None once it is gone."""
        versions = self.paths.get(path)
        if not versions or versions[-1].deleted or versions[-1].destroyed:
            return None
        return versions[-1].data

    def version(self, path: str) -> int:
        return len(self.paths.get(path, []))

    def delete_version(self, path: str) -> None:
        self.paths[path][-1].deleted = True

    def destroy_version(self, path: str) -> None:
        self.paths[path][-1].destroyed = True

    def snapshot(self) -> dict[str, list[tuple[bytes, bool, bool]]]:
        """Everything the mount holds, for a before and after comparison."""
        return {
            path: [(v.data, v.deleted, v.destroyed) for v in versions]
            for path, versions in self.paths.items()
        }

    def _metadata(self, path: str) -> dict[str, Any]:
        current = self.paths[path][-1]
        return {
            "version": len(self.paths[path]),
            "destroyed": current.destroyed,
            "deletion_time": _DELETED if current.deleted else "",
        }

    def _read(self, path: str) -> httpx.Response:
        if not self.paths.get(path):
            if self.not_found is not None:
                return httpx.Response(404, stream=_Body(self.not_found))
            return _reply(404, {"errors": []})
        metadata = self._metadata(path)
        if self.stored(path) is None and not self.serves_removed:
            # A removed version answers 404 with its metadata: the number a writer
            # names to replace it.
            return _reply(404, {"data": {"data": None, "metadata": metadata}})
        data = json.loads(self.paths[path][-1].data)
        return _reply(200, {"data": {"data": data, "metadata": metadata}})

    def _write(self, path: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        cas = body.get("options", {}).get("cas")
        if cas is not None and cas != self.version(path):
            refusal = "check-and-set parameter did not match the current version"
            return _reply(400, {"errors": [refusal]})
        self.paths.setdefault(path, []).append(_Version(json.dumps(body["data"]).encode()))
        return _reply(200, {"data": self._metadata(path)})

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._failure is not None:
            status, self._failure = self._failure, None
            return _reply(status, {"errors": ["scripted failure"]})
        if request.headers.get("X-Vault-Token") != self.token:
            return _reply(403, {"errors": ["permission denied"]})
        data, metadata = f"/v1/{self.mount}/data/", f"/v1/{self.mount}/metadata/"
        path = request.url.path
        if path.startswith(data) and request.method == "GET":
            reply = self._read(path.removeprefix(data))
            if self.after_read is not None:
                self.after_read(path.removeprefix(data))
            return reply
        if path.startswith(data) and request.method == "POST":
            return self._write(path.removeprefix(data), request)
        if path.startswith(metadata) and request.method == "DELETE":
            self.paths.pop(path.removeprefix(metadata), None)
            return _reply(204)
        return _reply(405, {"errors": ["unsupported operation"]})
