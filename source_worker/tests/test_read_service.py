import asyncio
import hashlib
import unittest
from typing import Literal
from unittest.mock import patch
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker import read_service
from loom_source_worker.http_service import create_app
from loom_source_worker.protocol import (
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    issue_read_grant,
    verify_read_grant,
)
from loom_source_worker.read_service import (
    BoundReader,
    CurrentAccess,
    Document,
    ReadFailure,
    ReadLimits,
    ReadResult,
    ReadService,
)
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send


async def _admitted(
    service: ReadService, token: str, operation: Literal["live", "check_access"]
) -> ReadResult:
    async with service.admitted_read(token, operation) as (result, _):
        return result


class _Backend:
    def __init__(self, binding: ConnectionBinding) -> None:
        self.binding = binding
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.return_identity: str | None = None
        self.payload = "actualité"
        self.title = "Title"
        self.calls: list[str] = []

    async def resolve(self, binding: ReadBinding) -> BoundReader:
        return self

    async def current(self, binding: ReadBinding) -> ConnectionBinding:
        return self.binding

    async def read_exact(
        self, resource_id: str, *, authorize: CurrentAccess, deadline: float
    ) -> Document:
        await authorize()
        self.calls.append(resource_id)
        self.started.set()
        await self.release.wait()
        return Document(self.return_identity or resource_id, self.title, self.payload)


class TestReadService(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.binding = ReadBinding(
            worker_id=uuid4(),
            org="org",
            namespace="team",
            source_id=uuid4(),
            selection_generation=2,
            requester="alice",
            connection_id=uuid4(),
            connection_generation=1,
            profile_digest="d" * 64,
            resource_id="urn:resource:exact",
        )
        self.backend = _Backend(
            ConnectionBinding(
                worker_id=self.binding.worker_id,
                org=self.binding.org,
                owner=self.binding.requester,
                connection_id=self.binding.connection_id,
                generation=self.binding.connection_generation,
                profile_digest=self.binding.profile_digest,
            )
        )

    def _service(self, *, timeout: float = 1) -> ReadService:
        return ReadService(
            worker_id=self.binding.worker_id,
            issuer="loom",
            verifier=self.key.public_key(),
            backend=self.backend,
            limits=ReadLimits(
                concurrent=2, concurrent_per_org=1, timeout_seconds=timeout, content_bytes=128
            ),
        )

    def _token(self, grant: ReadGrant) -> str:
        return issue_read_grant(grant, issuer="loom", key=self.key, lifetime_seconds=10)

    def _live(self) -> ReadGrant:
        return ReadGrant(request_id=uuid4(), operation="live", binding=self.binding)

    async def test_live_and_access_check_are_separate(self) -> None:
        service = self._service()
        live = self._live()
        proof = ReadGrant(request_id=uuid4(), operation="check_access", binding=self.binding)
        result = await _admitted(service, self._token(live), "live")
        checked = await _admitted(service, self._token(proof), "check_access")
        self.assertEqual(result.request_id, live.request_id)
        self.assertEqual(result.document, Document(self.binding.resource_id, "Title", "actualité"))
        self.assertIsNone(checked.document)
        self.assertEqual(checked.content_sha256, hashlib.sha256("actualité".encode()).hexdigest())
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await _admitted(service, self._token(proof), "live")
        self.assertEqual(self.backend.calls, [self.binding.resource_id] * 2)

    async def test_other_account_cannot_reuse_a_team_connection(self) -> None:
        bob = self.binding.model_copy(update={"requester": "bob"})
        grant = ReadGrant(request_id=uuid4(), operation="live", binding=bob)
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await _admitted(self._service(), self._token(grant), "live")
        self.assertEqual(self.backend.calls, [])

    async def test_revocation_before_response_refuses_data(self) -> None:
        self.backend.release.clear()
        service = self._service()
        read = asyncio.create_task(_admitted(service, self._token(self._live()), "live"))
        await self.backend.started.wait()
        self.backend.binding = self.backend.binding.model_copy(update={"generation": 2})
        self.backend.release.set()
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await read

    async def test_revocation_precedes_output_limit_refusal(self) -> None:
        self.backend.payload = "é" * 65
        service = self._service()
        with self.assertRaisesRegex(ReadFailure, "^unsupported$"):
            await _admitted(service, self._token(self._live()), "live")

        self.backend.release.clear()
        self.backend.started.clear()
        read = asyncio.create_task(_admitted(service, self._token(self._live()), "live"))
        try:
            await self.backend.started.wait()
            self.backend.binding = self.backend.binding.model_copy(update={"generation": 2})
        finally:
            self.backend.release.set()
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await read
        self.assertEqual(self.backend.calls, [self.binding.resource_id] * 2)

    async def test_wrong_resource_and_large_utf8_body_are_never_returned(self) -> None:
        service = self._service()
        self.backend.return_identity = "urn:another-document"
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await _admitted(service, self._token(self._live()), "live")
        self.backend.return_identity = None
        self.backend.payload = "é" * 65
        with self.assertRaisesRegex(ReadFailure, "^unsupported$"):
            await _admitted(service, self._token(self._live()), "live")

    async def test_saturation_and_cancellation_release_the_live_slot(self) -> None:
        self.backend.release.clear()
        service = self._service()
        read = asyncio.create_task(_admitted(service, self._token(self._live()), "live"))
        await self.backend.started.wait()
        with self.assertRaisesRegex(ReadFailure, "^overloaded$"):
            await _admitted(service, self._token(self._live()), "live")
        read.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await read
        self.backend.release.set()
        self.assertIsNotNone((await _admitted(service, self._token(self._live()), "live")).document)

    async def test_http_render_must_finish_before_the_effective_deadline(self) -> None:
        for budget, read_seconds in (("read", 1), ("grant", 15)):
            for expired in (False, True):
                with self.subTest(budget=budget, expired=expired):
                    await self._assert_render_deadline(read_seconds, expired)

    async def _assert_render_deadline(self, read_seconds: float, expired: bool) -> None:
        token = self._token(self._live())
        _, expires_at = verify_read_grant(
            token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
        )
        app = create_app(self._service(timeout=read_seconds))
        loop = asyncio.get_running_loop()
        now = loop.time()
        budget = min(read_seconds, 10)
        elapsed = 0.0
        render = JSONResponse.render
        frames: list[Message] = []

        def render_with_clock(response: JSONResponse, content: dict[str, object]) -> bytes:
            nonlocal elapsed
            encoded = render(response, content)
            if content["status"] == "ok":
                elapsed += budget if expired else budget / 2
            return encoded

        async def record_app(scope: Scope, receive: Receive, send: Send) -> None:
            async def record(message: Message) -> None:
                frames.append(message)
                await send(message)

            await app(scope, receive, record)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=record_app), base_url="http://worker.test"
        ) as worker:
            with (
                patch.object(loop, "time", lambda: now + elapsed),
                patch.object(read_service, "time") as wall,
                patch.object(JSONResponse, "render", render_with_clock),
            ):
                wall.time.side_effect = lambda: expires_at - 10 + elapsed
                response = await worker.post(
                    "/v1/live", headers={"Authorization": f"Bearer {token}"}
                )
            self.assertEqual(
                [frame["type"] for frame in frames],
                ["http.response.start", "http.response.body"],
            )
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            if expired:
                self.assertEqual(
                    (frames[0]["status"], response.json()), (504, {"status": "timeout"})
                )
                self.assertNotIn(self.backend.payload.encode(), frames[1]["body"])
                retry = await worker.post(
                    "/v1/live", headers={"Authorization": f"Bearer {self._token(self._live())}"}
                )
                self.assertEqual(retry.status_code, 200)
            else:
                self.assertEqual(frames[0]["status"], 200)
                self.assertEqual(response.json()["document"]["text"], self.backend.payload)

    async def test_http_query_or_body_is_invalid_not_denied(self) -> None:
        app = create_app(self._service(timeout=3))
        auth = {"authorization": "Bearer " + self._token(self._live())}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://worker.test"
        ) as client:
            for reply in (
                await client.post("/v1/live?x=1", headers=auth),
                await client.post("/v1/live", headers=auth, content=b"x"),
            ):
                self.assertEqual(reply.status_code, 400)
                self.assertEqual(reply.json(), {"status": "invalid"})

    async def test_http_grant_and_binding_refusals_name_no_upstream_reason(self) -> None:
        # Only the upstream's own refusal names `upstream_access`: Loom retires a stored
        # copy on it, never on a grant this worker cannot verify.
        app = create_app(self._service(timeout=3))
        other = Ed25519PrivateKey.generate()
        tokens = {
            "signature": issue_read_grant(
                self._live(), issuer="loom", key=other, lifetime_seconds=10
            ),
            "issuer": issue_read_grant(
                self._live(), issuer="other", key=self.key, lifetime_seconds=10
            ),
            "operation": self._token(
                ReadGrant(request_id=uuid4(), operation="check_access", binding=self.binding)
            ),
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://worker.test"
        ) as client:
            replies = [
                await client.post("/v1/live", headers={"authorization": "Bearer " + token})
                for token in tokens.values()
            ]
            replies.append(await client.post("/v1/live"))
            self.backend.return_identity = "urn:resource:other"
            replies.append(
                await client.post(
                    "/v1/live", headers={"authorization": "Bearer " + self._token(self._live())}
                )
            )
        for reply in replies:
            self.assertEqual(reply.status_code, 403)
            self.assertEqual(reply.json(), {"status": "denied"})

    async def test_http_upstream_denial_names_its_reason(self) -> None:
        async def refused(*_args: object, **_kwargs: object) -> Document:
            raise ReadFailure("denied", upstream_access=True)

        self.backend.read_exact = refused  # type: ignore[method-assign]
        app = create_app(self._service(timeout=3))
        auth = {"authorization": "Bearer " + self._token(self._live())}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://worker.test"
        ) as client:
            reply = await client.post("/v1/live", headers=auth)
        self.assertEqual(reply.status_code, 403)
        self.assertEqual(reply.json(), {"status": "denied", "reason": "upstream_access"})

    async def test_http_body_backpressure_holds_the_org_slot(self) -> None:
        app = create_app(self._service(timeout=3))
        sending = asyncio.Event()
        drain = asyncio.Event()

        async def blocked_app(scope, receive, send):
            async def send_when_ready(message):
                if message["type"] == "http.response.body":
                    sending.set()
                    await drain.wait()
                await send(message)

            await app(scope, receive, send_when_ready)

        def headers():
            return {"Authorization": "Bearer " + self._token(self._live())}

        async with (
            asyncio.timeout(2),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=blocked_app), base_url="http://worker.test"
            ) as slow,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://worker.test"
            ) as peer,
        ):
            first = asyncio.create_task(slow.post("/v1/live", headers=headers()))
            try:
                await sending.wait()
                refused = await peer.post("/v1/live", headers=headers())
                self.assertEqual(
                    (refused.status_code, refused.json()), (429, {"status": "overloaded"})
                )
                self.assertEqual(len(self.backend.calls), 1)
            finally:
                drain.set()
                self.assertEqual((await first).status_code, 200)
            self.assertEqual((await peer.post("/v1/live", headers=headers())).status_code, 200)

    async def test_partial_response_deadline_and_disconnect_release_the_slot(self) -> None:
        for reason in ("deadline", "disconnect"):
            with self.subTest(reason=reason):
                await self._assert_partial_response_releases_slot(reason)

    async def _assert_partial_response_releases_slot(self, reason: str) -> None:
        service = self._service(timeout=0.15 if reason == "deadline" else 3)
        app = create_app(service)
        sending = asyncio.Event()
        disconnected = asyncio.Event()
        cancelled = asyncio.Event()
        frames = []

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                sending.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            frames.append(message["type"])

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/live",
            "query_string": b"",
            "headers": [(b"authorization", ("Bearer " + self._token(self._live())).encode())],
        }
        async with asyncio.timeout(2):
            response = asyncio.create_task(app(scope, receive, send))
            await sending.wait()
            if reason == "disconnect":
                disconnected.set()
            await response
        self.assertTrue(cancelled.is_set())
        self.assertEqual(frames, ["http.response.start"])
        self.assertIsNotNone((await _admitted(service, self._token(self._live()), "live")).document)

    async def test_a_read_that_times_out_is_not_rechecked(self) -> None:
        # The reader reports timeout after a revocation: timeout wins, with no recheck.
        checks = 0
        current = self.backend.current

        async def counted(binding: ReadBinding) -> ConnectionBinding:
            nonlocal checks
            checks += 1
            return await current(binding)

        async def times_out(resource_id: str, *, authorize: CurrentAccess, deadline: float):
            self.backend.binding = self.backend.binding.model_copy(update={"generation": 2})
            raise ReadFailure("timeout")

        self.backend.current = counted  # type: ignore[method-assign]
        self.backend.read_exact = times_out  # type: ignore[method-assign]
        with self.assertRaisesRegex(ReadFailure, "^timeout$"):
            await _admitted(self._service(), self._token(self._live()), "live")
        self.assertEqual(checks, 0)

    async def test_a_title_is_bounded_at_2048_utf8_bytes(self) -> None:
        service = self._service()
        self.backend.title = "é" * 1024  # 2,048 bytes
        result = await _admitted(service, self._token(self._live()), "live")
        self.assertEqual(result.document.title, self.backend.title)
        self.backend.title = "é" * 1025
        with self.assertRaisesRegex(ReadFailure, "^unsupported$"):
            await _admitted(service, self._token(self._live()), "live")

    async def test_an_empty_document_is_unsupported(self) -> None:
        self.backend.payload = ""
        with self.assertRaisesRegex(ReadFailure, "^unsupported$"):
            await _admitted(self._service(), self._token(self._live()), "live")

    async def test_stalled_upstream_has_a_distinct_timeout(self) -> None:
        self.backend.release.clear()
        with self.assertRaisesRegex(ReadFailure, "^timeout$"):
            await _admitted(self._service(timeout=0.03), self._token(self._live()), "live")
