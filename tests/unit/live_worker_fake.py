"""A scripted source worker for live reads: a real `WorkerReadChannel` over a transport
that verifies the grant Loom signed and answers one document."""

from __future__ import annotations

import hashlib
import json
import ssl
import time
from typing import Any
from uuid import UUID

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app.mcp_worker_read import WorkerReadChannel


def scripted_live_worker(
    *, worker_id: UUID, resource_id: str, text: str
) -> tuple[WorkerReadChannel, list[dict[str, Any]]]:
    """The channel of worker `worker_id`, which answers `text` for `resource_id`, and the
    grant of each request it was sent. The caller closes the channel."""
    signing_key = Ed25519PrivateKey.generate()
    grants: list[dict[str, Any]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            signing_key.public_key(),
            algorithms=["EdDSA"],
            audience=f"urn:loom:source-worker:{worker_id}",
            issuer="loom",
        )
        grant = claims["grant"]
        grants.append(grant)
        assert request.url.path == "/v1/live"
        payload = {
            "status": "ok",
            "request_id": grant["request_id"],
            "fetched_at": int(time.time()),
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "document": {
                "resource_id": resource_id,
                "title": "Document",
                "text": text,
                "revision": "fixture-1",
                "source_link": "https://source.example/document",
                "mime_type": "text/plain",
            },
        }
        return httpx.Response(
            200,
            stream=httpx.ByteStream(json.dumps(payload).encode()),
            headers={"Content-Type": "application/json"},
        )

    channel = WorkerReadChannel(
        worker_id=worker_id,
        origin="https://worker.example.test",
        issuer="loom",
        signing_key=signing_key,
        grant_seconds=5,
        max_response_bytes=4096,
        tls=ssl.create_default_context(),
        _transport=httpx.MockTransport(answer),
    )
    return channel, grants
