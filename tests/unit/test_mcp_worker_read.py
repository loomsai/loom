import asyncio
import hashlib
import json
import ssl
import unittest
from dataclasses import replace
from functools import partial
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app import mcp_worker_protected
from server.knowledge.app.mcp_worker_authority import RequestedResource
from server.knowledge.app.mcp_worker_live import read_selected_live
from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory, protected_live_read
from server.knowledge.app.mcp_worker_read import (
    _CAPABILITIES_BYTES,
    _CLOCK_SKEW_S,
    WorkerAccountScope,
    WorkerCapabilities,
    WorkerListing,
    WorkerReadChannel,
    WorkerReadRefused,
    WorkerReadScope,
    WorkerWatch,
    live_grant_seconds,
)
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.knowledge.domain.source_fields import display_link


def _json_response(body: dict) -> httpx.Response:
    stream = httpx.ByteStream(json.dumps(body).encode())
    return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=stream)


class TestWorkerReadChannel(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        worker_id, connection_id = uuid4(), uuid4()
        self.scope = WorkerReadScope(
            worker_id=worker_id,
            org="org",
            namespace="team",
            source_id=uuid4(),
            selection_generation=3,
            requester="alice",
            connection_id=connection_id,
            connection_generation=2,
            profile_digest="e" * 64,
            approval_generation=4,
            resource_id="urn:source:Résumé",
            source_owner=ReaderConnection("alice", worker_id, connection_id, 2, "e" * 64),
        )

    async def _wire_fixture(
        self,
        request: httpx.Request,
        *,
        text: str = "alpha",
        digest: str | None = None,
    ) -> httpx.Response:
        grant = jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            audience=f"urn:loom:source-worker:{self.scope.worker_id}",
            issuer="loom",
        )
        claims = grant["grant"]
        binding = claims["binding"]
        self.assertEqual(claims["version"], 1)
        self.assertEqual(request.method, "POST")
        self.assertEqual(binding["org"], "org")
        self.assertEqual(binding["namespace"], "team")
        self.assertEqual(binding["connection_id"], str(self.scope.connection_id))
        if binding["requester"] != "alice":
            return httpx.Response(403)
        if request.url.path == "/v1/live":
            self.assertEqual(claims["operation"], "live")
            document = {
                "resource_id": binding["resource_id"],
                "title": "Unpublished",
                "text": text,
                "revision": None,
                "source_link": None,
                "mime_type": "text/plain",
            }
        else:
            self.assertEqual(
                (request.url.path, claims["operation"]), ("/v1/check-access", "check_access")
            )
            document = None

        async def wire():
            yield json.dumps(
                {
                    "status": "ok",
                    "request_id": claims["request_id"],
                    "fetched_at": grant["iat"],
                    "content_sha256": digest or hashlib.sha256(text.encode()).hexdigest(),
                    "document": document,
                }
            ).encode()

        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=wire())

    def _channel(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        max_inflight: int = 8,
        max_response_bytes: int = 8192,
        copy_slots: int = 1,
        grant_seconds: int = 5,
        tls: ssl.SSLContext | None = None,
    ) -> WorkerReadChannel:
        if transport is None:
            transport = httpx.MockTransport(self._wire_fixture)
        channel = WorkerReadChannel(
            worker_id=self.scope.worker_id,
            origin="https://source-worker.example.test",
            issuer="loom",
            signing_key=self.key,
            grant_seconds=grant_seconds,
            max_response_bytes=max_response_bytes,
            max_inflight=max_inflight,
            copy_slots=copy_slots,
            tls=tls or ssl.create_default_context(),
            _transport=transport,
        )
        self.addAsyncCleanup(channel.close)
        return channel

    async def _authorized(self) -> WorkerReadScope:
        return self.scope

    async def test_channel_accepts_checked_live_wire(self) -> None:
        result = await self._channel().run(self.scope, require_current=self._authorized)
        self.assertEqual(result.document.resource_id, self.scope.resource_id)
        self.assertEqual(result.document.text, "alpha")
        self.assertEqual(result.content_sha256, hashlib.sha256(b"alpha").hexdigest())

    async def test_access_check_returns_the_digest_without_the_document(self) -> None:
        proof = await self._channel().check_access(self.scope, require_current=self._authorized)
        self.assertEqual(proof.content_sha256, hashlib.sha256(b"alpha").hexdigest())
        self.assertIsNone(proof.document)

    async def test_access_check_rechecks_authority_before_sending(self) -> None:
        sent = Mock(side_effect=self._wire_fixture)

        async def revoked() -> WorkerReadScope:
            return replace(self.scope, approval_generation=5)

        channel = self._channel(httpx.MockTransport(sent))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await channel.check_access(self.scope, require_current=revoked)
        sent.assert_not_called()

    async def test_access_check_refuses_an_answer_that_carries_content(self) -> None:
        async def with_document(request: httpx.Request) -> httpx.Response:
            claims = jwt.decode(
                request.headers["authorization"].removeprefix("Bearer "),
                options={"verify_signature": False},
            )
            body = {
                "status": "ok",
                "request_id": claims["grant"]["request_id"],
                "fetched_at": claims["iat"],
                "content_sha256": "a" * 64,
                "document": {"resource_id": self.scope.resource_id},
            }
            return _json_response(body)

        channel = self._channel(httpx.MockTransport(with_document))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await channel.check_access(self.scope, require_current=self._authorized)

    async def test_an_oversized_access_answer_is_unsupported(self) -> None:
        async def padded(request: httpx.Request) -> httpx.Response:
            return _json_response({"status": "ok", "padding": "x" * 2048})

        channel = self._channel(httpx.MockTransport(padded), max_response_bytes=25_000_000)
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await channel.check_access(self.scope, require_current=self._authorized)

    async def test_enrollment_posts_the_grant_to_its_own_path_within_its_capacity(self) -> None:
        seen: list[tuple[str, bytes, str]] = []

        async def enroll(request: httpx.Request) -> httpx.Response:
            seen.append((request.url.path, request.content, request.headers["authorization"]))
            return _json_response({"statement": "signed"})

        channel = self._channel(httpx.MockTransport(enroll))
        body = await channel.request_enrollment(self.scope.worker_id, "grant")
        self.assertEqual(json.loads(body), {"statement": "signed"})
        self.assertEqual(seen, [("/v1/enroll", b"{}", "Bearer grant")])
        for worker, token in ((uuid4(), "grant"), (self.scope.worker_id, "é")):
            with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
                await channel.request_enrollment(worker, token)
        self.assertEqual(len(seen), 1)

    async def test_channel_refuses_empty_or_oversize_text_after_the_digest(self) -> None:
        cases = (
            ("é" * 2_000_001, None, "unsupported"),
            ("a" * 4_000_001, None, "unsupported"),
            ("é" * 2_000_001, "0" * 64, "denied"),
            # The worker answers an empty document as unsupported; Loom does too.
            ("", None, "unsupported"),
            ("", "0" * 64, "denied"),
        )
        for text, digest, reason in cases:
            with self.subTest(chars=len(text), reason=reason):
                transport = httpx.MockTransport(
                    partial(self._wire_fixture, text=text, digest=digest)
                )
                channel = self._channel(transport, max_response_bytes=13_000_000)
                with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$"):
                    await channel.run(self.scope, require_current=self._authorized)

    async def test_each_worker_status_keeps_its_own_outcome(self) -> None:
        # A server error the table does not name reads as unavailable; any other as denied.
        cases = (
            (401, "denied"),
            (403, "denied"),
            (409, "reconnect"),
            (422, "unsupported"),
            (429, "overloaded"),
            (503, "unavailable"),
            (504, "timeout"),
            (500, "unavailable"),
            (502, "unavailable"),
            (400, "denied"),
        )
        for status, reason in cases:
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda request, s=status: httpx.Response(s))
                with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$"):
                    await self._channel(transport).run(self.scope, require_current=self._authorized)

    async def test_revoked_core_scope_blocks_a_successful_worker_reply(self) -> None:
        validations = 0

        async def revoked() -> WorkerReadScope:
            nonlocal validations
            validations += 1
            return replace(self.scope, selection_generation=4)

        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._channel().run(self.scope, require_current=revoked)
        self.assertEqual(validations, 1)

    async def test_a_scope_the_caller_just_resolved_is_checked_once_after_the_reply(self) -> None:
        validations = 0

        async def current() -> WorkerReadScope:
            nonlocal validations
            validations += 1
            return self.scope

        await self._channel().run(self.scope, require_current=current)
        self.assertEqual(validations, 1)

    async def test_different_requester_cannot_use_alices_connection(self) -> None:
        self.scope = replace(self.scope, requester="bob")
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._channel().run(self.scope, require_current=self._authorized)

    async def test_live_publication_rechecks_selection_after_fetch(self) -> None:
        channel = self._channel()
        tail = []

        async def retain(scope, validate, deadline) -> None:
            await validate()
            tail.append(validate)

        result = await read_selected_live(
            resolve=self._authorized,
            worker=lambda worker_id: channel if worker_id == self.scope.worker_id else None,
            retain=retain,
            deadline=asyncio.get_running_loop().time() + 2,
        )
        self.assertEqual(result.text, "alpha")
        self.assertEqual(result.resource_id, self.scope.resource_id)
        self.assertTrue(result.uri.endswith("#" + str(self.scope.source_id)))
        self.assertGreater(result.fetched_at, 0)
        self.assertEqual(len(tail), 1)
        self.scope = replace(self.scope, selection_generation=4)
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await tail[0]()

    async def _encode_live(self, text: str, *, request_id: int | str = 1, extra: str = ""):
        from types import SimpleNamespace

        from starlette.responses import JSONResponse

        from server.knowledge.api.models_source_live import KnowledgeSourceLiveInput
        from server.knowledge.api.ops_source_live import knowledge_source_live
        from server.knowledge.app.mcp_worker_live_op import read_source_live
        from server.transport.arg_check import response_body
        from server.transport.mcp_outcome import _success_response
        from server.transport.next_render import mcp_listing

        channel = self._channel(
            httpx.MockTransport(partial(self._wire_fixture, text=text)),
            max_response_bytes=25_000_000,
        )
        result = await channel.run(self.scope, require_current=self._authorized)
        self.assertEqual(result.document.text, text)
        retain = AsyncMock()
        request = KnowledgeSourceLiveInput(
            org=self.scope.org,
            namespace=self.scope.namespace,
            name="documents",
            resource_id=self.scope.resource_id,
        )

        async def read(_target, _directory, *, deadline):
            return await read_selected_live(
                resolve=self._authorized, worker=lambda _: channel, retain=retain, deadline=deadline
            )

        arguments = request.model_dump()
        if extra:
            arguments[extra] = True
        call = SimpleNamespace(
            req_id=request_id,
            op=knowledge_source_live,
            input_obj=request,
            arguments=arguments,
            auth=None,
            request_id="request",
            rl_ns=request.namespace,
            rl_org=request.org,
            toolset=None,
            listing=lambda: mcp_listing(None, None),
            reads_by_address=lambda: True,
        )
        with (
            patch("server.knowledge.app.mcp_worker_live_op.protected_live_read", read),
            patch("server.transport.post_rows.post_handler_rows", AsyncMock()),
        ):
            output = await read_source_live(request, Mock(spec=LiveSourceDirectory))
            mcp = await _success_response(call, output, 0, (None, None), None)
        http = response_body(knowledge_source_live, arguments, output)
        return retain, JSONResponse(http).body, JSONResponse(mcp).body

    async def test_live_refuses_unpublishable_worker_content_before_retaining_it(self) -> None:
        for size in (1_400_000, 4_000_000):
            with self.subTest(size=size):
                retain, http, mcp = await self._encode_live("\x01" * size)
                retain.assert_not_awaited()
                self.assertLess(len(http), 1_024)
                self.assertLess(len(mcp), 1_024)
                result = json.loads(mcp)["result"]
                for payload in (
                    json.loads(http),
                    result["structuredContent"],
                    json.loads(result["content"][0]["text"]),
                ):
                    self.assertEqual(payload["status"], "unsupported")
                    self.assertIsNone(payload.get("document"))

    async def test_live_preserves_content_fitting_both_encodings(self) -> None:
        text = "\x01" * 1_200_000
        request_id = "x" * 4094
        extra = "unknown-" + "y" * 1000
        retain, http, mcp = await self._encode_live(text, request_id=request_id, extra=extra)
        retain.assert_awaited_once()
        self.assertLess(len(mcp), 16 * 1024 * 1024)
        envelope = json.loads(mcp)
        self.assertEqual(envelope["id"], request_id)
        result = envelope["result"]
        for payload in (
            json.loads(http),
            result["structuredContent"],
            json.loads(result["content"][0]["text"]),
        ):
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["document"]["text"], text)
            self.assertEqual(payload["ignored_args"], [extra])

    async def test_expired_publication_is_never_retained(self) -> None:
        deadline = asyncio.get_running_loop().time() - 1
        with (
            patch.object(mcp_worker_protected, "_require_context"),
            patch.object(mcp_worker_protected.session_admission, "require", AsyncMock()),
            patch.object(mcp_worker_protected.request_tail, "retain_publication") as retain,
        ):
            with self.assertRaisesRegex(WorkerReadRefused, "^timeout$"):
                await mcp_worker_protected._retain(Mock(org="org"), AsyncMock(), deadline)
        retain.assert_not_called()

    async def test_unprotected_request_cannot_look_up_any_worker_or_source(self) -> None:
        def refuse(*args):
            self.fail("directory was used by an unprotected request")

        directory = LiveSourceDirectory(refuse, refuse, refuse, refuse, refuse, refuse, refuse)
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await protected_live_read(
                RequestedResource("org", "team", "source", self.scope.resource_id),
                directory,
                deadline=asyncio.get_running_loop().time() + 2,
            )

    def test_only_https_document_links_are_rendered_as_links(self) -> None:
        url = "https://source.example.test/document#section"
        self.assertEqual(display_link(url), url)
        for untrusted in ("urn:ref", "https://name@source.example.test/doc", "https://[invalid"):
            self.assertIsNone(display_link(untrusted))

    async def test_refuses_worker_redirect_without_forwarding_grant(self) -> None:
        seen = []

        async def redirect(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.host)
            return httpx.Response(307, headers={"Location": "https://upstream.example.test/mcp"})

        channel = self._channel(httpx.MockTransport(redirect))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await channel.run(self.scope, require_current=self._authorized)
        self.assertEqual(seen, ["source-worker.example.test"])

    async def test_live_capacity_refuses_without_opening_another_request(self) -> None:
        started = asyncio.Event()

        async def wait_for_cancel(request: httpx.Request) -> httpx.Response:
            started.set()
            await asyncio.Future[None]()
            raise AssertionError("waiting request was not cancelled")

        channel = self._channel(httpx.MockTransport(wait_for_cancel), max_inflight=1)
        blocked = asyncio.create_task(channel.run(self.scope, require_current=self._authorized))
        await started.wait()
        try:
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.run(self.scope, require_current=self._authorized)
        finally:
            blocked.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await blocked

    def _blocking(self) -> tuple[httpx.MockTransport, asyncio.Condition, list[str]]:
        """A worker whose requests block until cancelled; `arrived` signals each one."""
        arrived = asyncio.Condition()
        paths: list[str] = []

        async def wait_for_cancel(request: httpx.Request) -> httpx.Response:
            async with arrived:
                paths.append(request.url.path)
                arrived.notify_all()
            await asyncio.Future[None]()
            raise AssertionError("waiting request was not cancelled")

        return httpx.MockTransport(wait_for_cancel), arrived, paths

    @staticmethod
    async def _until(arrived: asyncio.Condition, paths: list[str], count: int) -> None:
        # Bounded, so a request that never arrives fails the test instead of hanging it.
        async with asyncio.timeout(5), arrived:
            await arrived.wait_for(lambda: len(paths) >= count)

    async def test_each_check_share_refuses_past_its_slots_and_frees_them_on_cancel(self):
        transport, arrived, paths = self._blocking()
        # The sync share holds as many slots as a sync turn sends requests at once.
        slots = 3
        channel = self._channel(transport, max_inflight=1, copy_slots=slots)

        def stored():
            return channel.check_access(self.scope, require_current=self._authorized)

        held = [asyncio.create_task(stored()) for _ in range(slots)]
        await self._until(arrived, paths, slots)
        try:
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await stored()
            # Copies take the same share: a turn's checks and copies are counted together.
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.copy(self.scope, require_current=self._authorized)
            # Proofs keep their own slots while stored checks are full.
            async with channel.selection_proof() as check:
                proof = asyncio.create_task(check(self.scope, require_current=self._authorized))
                await self._until(arrived, paths, slots + 1)
                proof.cancel()
                await asyncio.gather(proof, return_exceptions=True)
        finally:
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        # The held stored checks and the proof's check reached the worker; the refused one
        # sent nothing.
        self.assertEqual(len(paths), slots + 1)
        # Cancelling freed every slot: a full share of each kind reaches the worker again.
        async with channel.selection_proof() as check:
            again = [asyncio.create_task(stored()) for _ in range(slots)]
            again.append(asyncio.create_task(check(self.scope, require_current=self._authorized)))
            try:
                await self._until(arrived, paths, 2 * (slots + 1))
            finally:
                for task in again:
                    task.cancel()
                await asyncio.gather(*again, return_exceptions=True)

    async def test_a_copy_reads_live_content_in_the_sync_share(self) -> None:
        reading = await self._channel().copy(self.scope, require_current=self._authorized)
        self.assertEqual(reading.document.text, "alpha")
        transport, arrived, paths = self._blocking()
        slots = 2
        channel = self._channel(transport, max_inflight=1, copy_slots=slots)

        def copy():
            return channel.copy(self.scope, require_current=self._authorized)

        # As many copies in flight as a sync turn sends at once fill the share.
        held = [asyncio.create_task(copy()) for _ in range(slots)]
        await self._until(arrived, paths, slots)
        try:
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await copy()
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.check_access(self.scope, require_current=self._authorized)
            # Copies never take a live read's slot.
            live = asyncio.create_task(channel.run(self.scope, require_current=self._authorized))
            await self._until(arrived, paths, slots + 1)
            live.cancel()
            await asyncio.gather(live, return_exceptions=True)
        finally:
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        self.assertEqual(paths, ["/v1/live"] * (slots + 1))

    async def test_a_copy_checks_its_scope_once_after_the_reply(self) -> None:
        # The caller resolved the scope just before; the channel checks it again only
        # after the worker's reply.
        checks = 0

        async def changed() -> WorkerReadScope:
            nonlocal checks
            checks += 1
            return replace(self.scope, approval_generation=5)

        sent = Mock(side_effect=self._wire_fixture)
        channel = self._channel(httpx.MockTransport(sent))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await channel.copy(self.scope, require_current=changed)
        sent.assert_called_once()
        self.assertEqual(checks, 1)

    async def test_only_the_workers_named_upstream_denial_is_marked(self) -> None:
        marker = {"status": "denied", "reason": "upstream_access"}
        as_json = {"Content-Type": "application/json"}
        cases = [
            (403, as_json, marker, True),
            (403, as_json, {"status": "denied"}, False),
            (403, {}, None, False),
            (403, as_json, marker | {"extra": 1}, False),
            (403, as_json, marker | {"reason": "x" * 300}, False),
            (403, {"Content-Type": "text/plain"}, marker, False),
            (200, {"Content-Type": "text/html"}, {}, False),
        ]
        for status, headers, body, named in cases:
            with self.subTest(status=status, body=body, named=named):

                def answer(
                    request: httpx.Request, status=status, headers=headers, body=body
                ) -> httpx.Response:
                    content = b"" if body is None else json.dumps(body).encode()
                    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))

                channel = self._channel(httpx.MockTransport(answer))
                with self.assertRaises(WorkerReadRefused) as refused:
                    await channel.copy(self.scope, require_current=self._authorized)
                self.assertEqual(refused.exception.reason, "denied")
                self.assertIs(refused.exception.upstream_access, named)

    async def test_a_failed_check_frees_its_slot(self) -> None:
        for status, reason in ((503, "unavailable"), (403, "denied")):
            with self.subTest(reason=reason):
                sent: list[str] = []

                def answer(
                    request: httpx.Request, status: int = status, sent: list[str] = sent
                ) -> httpx.Response:
                    sent.append(request.url.path)
                    return httpx.Response(status)

                channel = self._channel(httpx.MockTransport(answer))
                # More attempts than the share holds; each reaching the worker shows the one
                # before freed its slot.
                for _ in range(3):
                    with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$"):
                        await channel.check_access(self.scope, require_current=self._authorized)
                self.assertEqual(len(sent), 3)

    async def test_an_authorization_request_sends_no_body_and_holds_an_enroll_slot(self) -> None:
        seen = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def worker(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    request.url.path,
                    request.content,
                    request.headers.get("content-length"),
                    request.headers.get("content-type"),
                    request.headers["authorization"],
                )
            )
            if len(seen) > 2:
                if len(seen) == 4:
                    entered.set()
                await release.wait()
            return _json_response({"status": "ok", "generation": 1})

        channel = self._channel(httpx.MockTransport(worker))
        worker_id = self.scope.worker_id
        await channel.request_authorization(worker_id, "authorize_start", "start-grant")
        answer = await channel.request_authorization(worker_id, "authorize_finish", "finish-grant")
        self.assertEqual(json.loads(answer), {"status": "ok", "generation": 1})
        self.assertEqual(
            seen,
            [
                ("/v1/authorize/start", b"", "0", None, "Bearer start-grant"),
                ("/v1/authorize/finish", b"", "0", None, "Bearer finish-grant"),
            ],
        )
        for other, token in ((uuid4(), "grant"), (worker_id, ""), (worker_id, "x" * 8193)):
            with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
                await channel.request_authorization(other, "authorize_start", token)
        self.assertEqual(len(seen), 2)
        # One authorization and one enrollment in flight fill the share of two.
        held = [
            asyncio.create_task(channel.request_authorization(worker_id, "authorize_start", "g")),
            asyncio.create_task(channel.request_enrollment(worker_id, "grant")),
        ]
        await entered.wait()  # both reached the worker
        try:
            for operation in ("authorize_start", "authorize_finish"):
                with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                    await channel.request_authorization(worker_id, operation, "g")
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.request_enrollment(worker_id, "grant")
        finally:
            release.set()
            await asyncio.gather(*held)
        # A freed slot serves the next one.
        await channel.request_authorization(worker_id, "authorize_finish", "g")

    async def test_a_revoke_request_sends_no_body_and_holds_an_enroll_slot(self) -> None:
        seen = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def worker(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    request.url.path,
                    request.content,
                    request.headers.get("content-length"),
                    request.headers.get("content-type"),
                    request.headers["authorization"],
                )
            )
            if len(seen) > 1:
                if len(seen) == 3:
                    entered.set()
                await release.wait()
            return _json_response({"status": "ok", "credential": "deleted"})

        channel = self._channel(httpx.MockTransport(worker))
        worker_id = self.scope.worker_id
        answer = await channel.request_authorization(worker_id, "authorize_revoke", "revoke-grant")
        self.assertEqual(json.loads(answer), {"status": "ok", "credential": "deleted"})
        self.assertEqual(seen, [("/v1/authorize/revoke", b"", "0", None, "Bearer revoke-grant")])
        # Two revocations in flight fill the enrollment share of two.
        held = [
            asyncio.create_task(channel.request_authorization(worker_id, "authorize_revoke", "g"))
            for _ in range(2)
        ]
        await entered.wait()  # both reached the worker
        try:
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.request_authorization(worker_id, "authorize_revoke", "g")
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.request_enrollment(worker_id, "grant")
        finally:
            release.set()
            await asyncio.gather(*held)
        self.assertEqual(len(seen), 3)

    async def test_an_oversize_authorization_answer_is_refused(self) -> None:
        sizes = {"authorize_start": 8192 + 256, "authorize_finish": 256, "authorize_revoke": 256}
        for operation, limit in sizes.items():
            for size, refused in ((limit, False), (limit + 1, True)):
                content = json.dumps({"pad": ""}).encode()
                content = content[:-2] + b"x" * (size - len(content)) + content[-2:]
                self.assertEqual(len(content), size)

                def worker(request: httpx.Request, content: bytes = content) -> httpx.Response:
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "application/json"},
                        stream=httpx.ByteStream(content),
                    )

                channel = self._channel(httpx.MockTransport(worker))
                call = channel.request_authorization(self.scope.worker_id, operation, "grant")
                if refused:
                    with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                        await call
                else:
                    self.assertEqual(bytes(await call), content)
        # A worker's own statuses map as an enrollment's do.
        for status, reason in ((429, "overloaded"), (403, "denied"), (503, "unavailable")):
            channel = self._channel(
                httpx.MockTransport(lambda request, s=status: httpx.Response(s))
            )
            with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$"):
                await channel.request_authorization(self.scope.worker_id, "authorize_start", "g")

    async def test_enrollment_refuses_past_its_share(self) -> None:
        transport, arrived, paths = self._blocking()
        channel = self._channel(transport)

        def enroll():
            return channel.request_enrollment(self.scope.worker_id, "grant")

        for reached in (2, 4):  # the second pair reaches the worker once the first is cancelled
            held = [asyncio.create_task(enroll()) for _ in range(2)]
            try:
                await self._until(arrived, paths, reached)
                with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                    await enroll()
                self.assertEqual(len(paths), reached)
            finally:
                for task in held:
                    task.cancel()
                await asyncio.gather(*held, return_exceptions=True)

    async def test_one_proof_reservation_at_a_time_released_however_it_ends(self) -> None:
        channel = self._channel()
        async with channel.selection_proof():
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                async with channel.selection_proof():
                    self.fail("a second proof reserved the share")
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            async with channel.selection_proof():
                raise WorkerReadRefused("denied")
        entered = asyncio.Event()

        async def hold() -> None:
            async with channel.selection_proof():
                entered.set()
                await asyncio.Future[None]()

        task = asyncio.create_task(hold())
        async with asyncio.timeout(5):
            await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with channel.selection_proof() as check:
            proof = await check(self.scope, require_current=self._authorized)
        self.assertIsNone(proof.document)

    # ---- one page of a person's own account ----------------------------------------

    def _account(self) -> WorkerAccountScope:
        scope = self.scope
        return WorkerAccountScope(
            scope.worker_id, "org", "team", "alice", scope.connection_id, 2, "e" * 64, 4
        )

    def _listing_worker(self, seen: list, **fields) -> httpx.MockTransport:
        """A source worker that answers one page of one resource; `fields` replace the
        reply's own. `seen` takes each request with its verified grant."""

        async def worker(request: httpx.Request) -> httpx.Response:
            claims = jwt.decode(
                request.headers["authorization"].removeprefix("Bearer "),
                self.key.public_key(),
                algorithms=["EdDSA"],
                audience=f"urn:loom:source-worker:{self.scope.worker_id}",
                issuer="loom",
            )
            seen.append((request, claims["grant"]))
            body = {
                "status": "ok",
                "request_id": claims["grant"]["request_id"],
                "items": [{"id": "doc:one", "title": "One"}],
                "next_cursor": None,
                "complete": True,
            }
            return _json_response(body | fields)

        return httpx.MockTransport(worker)

    async def _list(
        self, channel: WorkerReadChannel, query: str = "", cursor: str | None = None, current=None
    ) -> WorkerListing:
        account = self._account()

        async def same() -> WorkerAccountScope:
            return account

        return await channel.resources(
            account, query=query, cursor=cursor, require_current=current or same
        )

    async def test_a_listing_grant_binds_the_account_the_query_and_the_cursor_and_no_resource(
        self,
    ) -> None:
        seen: list = []
        channel = self._channel(self._listing_worker(seen))
        await self._list(channel)
        await self._list(channel, query="tide tables", cursor="page-2")
        binding = {
            "worker_id": str(self.scope.worker_id),
            "org": "org",
            "namespace": "team",
            "requester": "alice",
            "connection_id": str(self.scope.connection_id),
            "connection_generation": 2,
            "profile_digest": "e" * 64,
        }
        listed, searched = (grant for _, grant in seen)
        self.assertNotEqual(listed.pop("request_id"), searched.pop("request_id"))
        # Exactly these fields: no source, selection or resource id, and no approval
        # generation, which Loom rechecks itself.
        self.assertEqual(
            listed,
            {"version": 1, "operation": "list", "binding": binding, "query": "", "cursor": None},
        )
        self.assertEqual(
            searched,
            {
                "version": 1,
                "operation": "search",
                "binding": binding,
                "query": "tide tables",
                "cursor": "page-2",
            },
        )

    async def test_a_listing_posts_no_body_to_its_own_path(self) -> None:
        seen: list = []
        page = await self._list(self._channel(self._listing_worker(seen)), query="tide")
        [(request, _)] = seen
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/list"))
        self.assertEqual(request.content, b"")
        self.assertIsNone(request.headers.get("content-type"))
        self.assertEqual([(item.id, item.title) for item in page.items], [("doc:one", "One")])
        self.assertTrue(page.complete)
        self.assertIsNone(page.next_cursor)

    async def test_a_listing_reply_with_text_or_an_unknown_field_is_unsupported(self) -> None:
        item = {"id": "doc:one", "title": "One"}
        cases = (
            {"items": [item | {"text": "the body of the document"}]},
            {"items": [item | {"uri": "https://upstream.example.test/one"}]},
            {"fetched_at": 1},
            {"document": None},
            {"items": [{"id": "doc:one"}]},
            {"items": [item | {"title": 7}]},
        )
        for fields in cases:
            with self.subTest(fields=fields):
                channel = self._channel(self._listing_worker([], **fields))
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._list(channel)

    async def test_a_listing_reply_for_another_request_is_denied(self) -> None:
        channel = self._channel(self._listing_worker([], request_id=str(uuid4())))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._list(channel)

    async def test_a_complete_listing_with_a_next_cursor_is_unsupported(self) -> None:
        channel = self._channel(self._listing_worker([], next_cursor="page-2"))
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._list(channel)
        # The same cursor on a page that is not the last is a page.
        more = self._channel(self._listing_worker([], next_cursor="page-2", complete=False))
        self.assertEqual((await self._list(more)).next_cursor, "page-2")

    async def test_a_next_cursor_that_is_not_one_line_makes_the_page_unsupported(self) -> None:
        # The CLI prints the cursor for a person to copy: one that broke its line would
        # be copied in part.
        for cursor in ("page\n2", "page\x1b[2J", "page\u20282", "page\u20292"):
            with self.subTest(cursor=cursor):
                worker = self._listing_worker([], next_cursor=cursor, complete=False)
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._list(self._channel(worker))

    async def test_a_grant_over_the_byte_bound_is_not_sent(self) -> None:
        seen: list = []
        channel = self._channel(self._listing_worker(seen))
        # The longest plain query and cursor fit.
        await self._list(channel, query="q" * 1000, cursor="c" * 2048)
        self.assertEqual(len(seen), 1)
        # Each of these characters is twelve or six bytes of the grant's JSON.
        query, cursor = "\U0001f600" * 1000, "\u00e9" * 1024
        self.assertEqual(len(cursor.encode()), 2048)
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._list(channel, query=query, cursor=cursor)
        self.assertEqual(len(seen), 1)

    async def test_an_id_a_selection_cannot_name_makes_the_page_unsupported(self) -> None:
        good = {"id": "doc:one", "title": "One"}
        for identity in ("", "   ", "doc\x85two", "doc\ntwo", "x" * 2049):
            with self.subTest(identity=identity):
                items = [good, {"id": identity, "title": "Two"}]
                channel = self._channel(self._listing_worker([], items=items))
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._list(channel)

    async def test_a_listing_over_the_item_or_byte_bound_is_unsupported(self) -> None:
        def items(count: int) -> list[dict[str, str]]:
            return [{"id": f"doc:{n}", "title": "T"} for n in range(count)]

        roomy = self._channel(
            self._listing_worker([], items=items(1000)), max_response_bytes=1_000_000
        )
        self.assertEqual(len((await self._list(roomy)).items), 1000)
        over = self._channel(
            self._listing_worker([], items=items(1001)), max_response_bytes=1_000_000
        )
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._list(over)
        # 1,000 rows past the channel's response ceiling.
        small = self._channel(self._listing_worker([], items=items(1000)), max_response_bytes=8192)
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._list(small)
        long_title = [{"id": "doc:one", "title": "t" * 4097}]
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._list(self._channel(self._listing_worker([], items=long_title)))

    async def test_a_fifth_listing_is_overloaded_and_takes_no_live_slot(self) -> None:
        transport, arrived, paths = self._blocking()
        channel = self._channel(transport, max_inflight=1)
        held = [asyncio.create_task(self._list(channel)) for _ in range(4)]
        try:
            await self._until(arrived, paths, 4)
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await self._list(channel)
            self.assertEqual(paths, ["/v1/list"] * 4)
            # The one live slot is free: a live read reaches the worker meanwhile.
            held.append(
                asyncio.create_task(channel.run(self.scope, require_current=self._authorized))
            )
            await self._until(arrived, paths, 5)
            self.assertEqual(paths[-1], "/v1/live")
        finally:
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        # A freed slot serves the next listing.
        freed = asyncio.create_task(self._list(channel))
        await self._until(arrived, paths, 6)
        freed.cancel()
        await asyncio.gather(freed, return_exceptions=True)

    async def test_an_account_that_changed_during_the_listing_is_denied(self) -> None:
        account = self._account()
        for change in ({"connection_generation": 3}, {"approval_generation": 5}):
            with self.subTest(change=change):
                seen: list = []
                checks = 0

                async def changed(change=change) -> WorkerAccountScope:
                    nonlocal checks
                    checks += 1
                    return replace(account, **change)

                channel = self._channel(self._listing_worker(seen))
                with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
                    await self._list(channel, current=changed)
                # The worker answered; the check after its reply refused the page.
                self.assertEqual((len(seen), checks), (1, 1))

    # ---- what the server behind a person's own account supports --------------------

    _WORDS = {
        "listing": "supported",
        "search": "unsupported",
        "revisions": "unsupported",
        "removal_evidence": "unsupported",
        "subscriptions": "supported",
        "list_changes": "unsupported",
        "complete_enumeration": "unknown",
        "document_permissions": "unsupported",
    }

    def _capabilities_worker(self, seen: list, *, pad: int = 0, **reply) -> httpx.MockTransport:
        """A source worker that answers the eight words; `reply` replaces fields of the
        reply and `pad` adds that many spaces to its body. `seen` takes each request with
        its verified grant."""

        async def worker(request: httpx.Request) -> httpx.Response:
            claims = jwt.decode(
                request.headers["authorization"].removeprefix("Bearer "),
                self.key.public_key(),
                algorithms=["EdDSA"],
                audience=f"urn:loom:source-worker:{self.scope.worker_id}",
                issuer="loom",
            )
            seen.append((request, claims["grant"]))
            body = {
                "status": "ok",
                "request_id": claims["grant"]["request_id"],
                "capabilities": self._WORDS,
            }
            content = json.dumps(body | reply).encode() + b" " * pad
            return httpx.Response(
                200, headers={"Content-Type": "application/json"}, stream=httpx.ByteStream(content)
            )

        return httpx.MockTransport(worker)

    async def _capabilities(self, channel: WorkerReadChannel, current=None) -> WorkerCapabilities:
        account = self._account()

        async def same() -> WorkerAccountScope:
            return account

        return await channel.capabilities(account, require_current=current or same)

    async def test_capabilities_posts_an_account_grant_with_no_body(self) -> None:
        seen: list = []
        report = await self._capabilities(self._channel(self._capabilities_worker(seen)))
        [(request, grant)] = seen
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/capabilities"))
        self.assertEqual(request.content, b"")
        self.assertIsNone(request.headers.get("content-type"))
        grant.pop("request_id")
        # The account and nothing else: an empty query, no cursor, no source and no
        # resource, and no approval generation, which Loom rechecks itself.
        self.assertEqual(
            grant,
            {
                "version": 1,
                "operation": "capabilities",
                "binding": {
                    "worker_id": str(self.scope.worker_id),
                    "org": "org",
                    "namespace": "team",
                    "requester": "alice",
                    "connection_id": str(self.scope.connection_id),
                    "connection_generation": 2,
                    "profile_digest": "e" * 64,
                },
                "query": "",
                "cursor": None,
            },
        )
        self.assertEqual(report.capabilities.model_dump(), self._WORDS)

    async def test_a_reply_that_claims_permissions_removal_evidence_or_a_complete_listing_is_unsupported(
        self,
    ) -> None:
        for claim in (
            {"document_permissions": "supported"},
            {"removal_evidence": "supported"},
            {"complete_enumeration": "supported"},
            {"document_permissions": "unknown"},
            {"removal_evidence": "unknown"},
        ):
            with self.subTest(claim=claim):
                worker = self._capabilities_worker([], capabilities=self._WORDS | claim)
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._capabilities(self._channel(worker))

    async def test_a_reply_with_an_unknown_or_missing_key_is_unsupported(self) -> None:
        without = {key: word for key, word in self._WORDS.items() if key != "search"}
        cases = (
            {"capabilities": self._WORDS | {"pagination": "supported"}},
            {"capabilities": without},
            {"capabilities": self._WORDS | {"search": "partial"}},
            {"capabilities": self._WORDS | {"search": "unknown"}},
            {"capabilities": self._WORDS | {"revisions": True}},
            {"capabilities": None},
            {"description": "this server also deletes documents"},
            {"fetched_at": 1},
            {"status": "partial"},
        )
        for reply in cases:
            with self.subTest(reply=reply):
                worker = self._capabilities_worker([], **reply)
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._capabilities(self._channel(worker))

    async def test_a_listing_without_unknown_enumeration_is_unsupported(self) -> None:
        cases = (
            {"complete_enumeration": "unsupported"},  # with a listing
            {"listing": "unsupported"},  # an unknown enumeration with no listing
        )
        for claim in cases:
            with self.subTest(claim=claim):
                worker = self._capabilities_worker([], capabilities=self._WORDS | claim)
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._capabilities(self._channel(worker))
        # No listing and no enumeration agree.
        neither = self._WORDS | {"listing": "unsupported", "complete_enumeration": "unsupported"}
        worker = self._capabilities_worker([], capabilities=neither)
        report = await self._capabilities(self._channel(worker))
        self.assertEqual(report.capabilities.listing, "unsupported")

    async def test_a_capabilities_reply_over_its_byte_bound_is_unsupported(self) -> None:
        # The bound is the report's own, far below the channel's response ceiling.
        plain = len(json.dumps({"status": "ok", "request_id": str(uuid4())} | {"c": self._WORDS}))
        roomy = self._channel(self._capabilities_worker([], pad=_CAPABILITIES_BYTES - plain - 64))
        self.assertEqual((await self._capabilities(roomy)).status, "ok")
        over = self._channel(
            self._capabilities_worker([], pad=_CAPABILITIES_BYTES), max_response_bytes=1_000_000
        )
        with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
            await self._capabilities(over)

    async def test_a_reply_for_another_request_is_denied(self) -> None:
        channel = self._channel(self._capabilities_worker([], request_id=str(uuid4())))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._capabilities(channel)

    async def test_a_worker_that_does_not_know_the_route_is_denied(self) -> None:
        # A source worker one release behind answers the path as not found.
        channel = self._channel(httpx.MockTransport(lambda request: httpx.Response(404)))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._capabilities(channel)

    async def test_a_fifth_account_call_is_overloaded_and_takes_no_live_slot(self) -> None:
        transport, arrived, paths = self._blocking()
        channel = self._channel(transport, max_inflight=1)
        # Listings and capability reads share the four slots.
        held = [asyncio.create_task(self._list(channel)) for _ in range(2)]
        held += [asyncio.create_task(self._capabilities(channel)) for _ in range(2)]
        try:
            await self._until(arrived, paths, 4)
            for refused in (self._capabilities, self._list):
                with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                    await refused(channel)
            self.assertEqual(sorted(paths), ["/v1/capabilities"] * 2 + ["/v1/list"] * 2)
            # The one live slot is free: a live read reaches the worker meanwhile.
            held.append(
                asyncio.create_task(channel.run(self.scope, require_current=self._authorized))
            )
            await self._until(arrived, paths, 5)
            self.assertEqual(paths[-1], "/v1/live")
        finally:
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        # A freed slot serves the next capability read.
        freed = asyncio.create_task(self._capabilities(channel))
        await self._until(arrived, paths, 6)
        self.assertEqual(paths[-1], "/v1/capabilities")
        freed.cancel()
        await asyncio.gather(freed, return_exceptions=True)

    async def test_an_account_that_changed_during_the_read_is_denied(self) -> None:
        account = self._account()
        for change in ({"connection_generation": 3}, {"approval_generation": 5}):
            with self.subTest(change=change):
                seen: list = []
                checks = 0

                async def changed(change=change) -> WorkerAccountScope:
                    nonlocal checks
                    checks += 1
                    return replace(account, **change)

                channel = self._channel(self._capabilities_worker(seen))
                with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
                    await self._capabilities(channel, current=changed)
                # The worker answered; the check after its reply refused the words.
                self.assertEqual((len(seen), checks), (1, 1))

    # ---- change notices for one registration's selection ---------------------------

    def _watch_worker(self, seen: list, **fields) -> httpx.MockTransport:
        """A source worker that watches and heard nothing; `fields` replace the reply's
        own. `seen` takes each request with its verified grant."""

        async def worker(request: httpx.Request) -> httpx.Response:
            claims = jwt.decode(
                request.headers["authorization"].removeprefix("Bearer "),
                self.key.public_key(),
                algorithms=["EdDSA"],
                audience=f"urn:loom:source-worker:{self.scope.worker_id}",
                issuer="loom",
            )
            seen.append((request, claims["grant"]))
            body = {
                "status": "ok",
                "request_id": claims["grant"]["request_id"],
                "watching": True,
                "resumed": True,
                "changed": [],
                "list_changed": False,
            }
            return _json_response(body | fields)

        return httpx.MockTransport(worker)

    async def _watch(
        self, channel: WorkerReadChannel, ids: tuple[str, ...] = ("doc:one",), current=None
    ) -> WorkerWatch:
        account = self._account()

        async def same() -> WorkerAccountScope:
            return account

        return await channel.watch(
            account,
            source_id=self.scope.source_id,
            selection_generation=3,
            ids=ids,
            lease_seconds=1800,
            require_current=current or same,
        )

    async def test_the_watch_grant_binds_the_source_its_generation_the_lease_and_the_bodys_digest(
        self,
    ) -> None:
        seen: list = []
        ids = ("doc:one", "urn:source:Résumé")
        channel = self._channel(self._watch_worker(seen, changed=["urn:source:Résumé"]))
        answer = await self._watch(channel, ids)
        self.assertEqual((answer.watching, answer.changed), (True, ["urn:source:Résumé"]))
        [(request, grant)] = seen
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/watch"))
        self.assertEqual(request.headers["content-type"], "application/json")
        # The body is the ids alone, one compact JSON array in UTF-8, in the order given.
        body = '["doc:one","urn:source:Résumé"]'.encode()
        self.assertEqual(request.content, body)
        grant.pop("request_id")
        # Exactly these fields: no resource, and no approval generation, which Loom
        # rechecks itself.
        self.assertEqual(
            grant,
            {
                "version": 1,
                "operation": "watch",
                "binding": {
                    "worker_id": str(self.scope.worker_id),
                    "org": "org",
                    "namespace": "team",
                    "requester": "alice",
                    "connection_id": str(self.scope.connection_id),
                    "connection_generation": 2,
                    "profile_digest": "e" * 64,
                },
                "source_id": str(self.scope.source_id),
                "selection_generation": 3,
                "lease_seconds": 1800,
                "ids_sha256": hashlib.sha256(body).hexdigest(),
            },
        )

    async def test_a_watch_takes_a_sync_slot_and_no_account_slot(self) -> None:
        transport, arrived, paths = self._blocking()
        slots = 2
        channel = self._channel(transport, max_inflight=1, copy_slots=slots)
        held = [asyncio.create_task(self._watch(channel)) for _ in range(slots)]
        try:
            await self._until(arrived, paths, slots)
            # The sync share is full: no further watch, copy or check of a turn is sent.
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await self._watch(channel)
            with self.assertRaisesRegex(WorkerReadRefused, "^overloaded$"):
                await channel.copy(self.scope, require_current=self._authorized)
            self.assertEqual(paths, ["/v1/watch"] * slots)
            # The account share is untouched: all four of a person's listings are sent.
            held += [asyncio.create_task(self._list(channel)) for _ in range(4)]
            await self._until(arrived, paths, slots + 4)
            self.assertEqual(paths[slots:], ["/v1/list"] * 4)
        finally:
            for task in held:
                task.cancel()
            await asyncio.gather(*held, return_exceptions=True)
        # A freed slot serves the next watch.
        freed = asyncio.create_task(self._watch(channel))
        await self._until(arrived, paths, slots + 5)
        freed.cancel()
        await asyncio.gather(freed, return_exceptions=True)

    async def test_a_watch_reply_that_names_changes_while_not_watching_is_unsupported(self) -> None:
        silent = {"watching": False, "resumed": False}
        quiet = await self._watch(self._channel(self._watch_worker([], **silent)))
        self.assertEqual((quiet.watching, quiet.changed, quiet.list_changed), (False, [], False))
        cases = (
            silent | {"changed": ["doc:one"]},
            silent | {"list_changed": True},
            {"watching": False},  # resumed, which only a watching worker is
            {"changed": ["doc\ntwo"]},  # an id no selection can name
            {"changed": [f"doc:{n}" for n in range(241)]},
            {"list_changed": "yes"},
            {"fetched_at": 1},
            {"changed": None},
        )
        for fields in cases:
            with self.subTest(fields=fields):
                channel = self._channel(self._watch_worker([], **fields))
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._watch(channel)
        # A reply bound to another request, and an account that changed meanwhile.
        other = self._channel(self._watch_worker([], request_id=str(uuid4())))
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._watch(other)

        async def changed() -> WorkerAccountScope:
            return replace(self._account(), approval_generation=5)

        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._watch(self._channel(self._watch_worker([])), current=changed)

    async def test_a_selection_over_240_ids_sends_no_watch(self) -> None:
        seen: list = []
        channel = self._channel(self._watch_worker(seen))
        await self._watch(channel, tuple(f"doc:{n}" for n in range(240)))
        self.assertEqual(len(seen), 1)
        refused = (
            tuple(f"doc:{n}" for n in range(241)),
            (),
            # 240 ids whose JSON array is past the body's 524,288 bytes.
            tuple(f"{n:04d}" + "x" * 2200 for n in range(240)),
        )
        for ids in refused:
            with self.subTest(count=len(ids)):
                with self.assertRaisesRegex(WorkerReadRefused, "^unsupported$"):
                    await self._watch(channel, ids)
        self.assertEqual(len(seen), 1)

    async def test_a_watch_grant_ends_before_the_channel_stops_waiting(self) -> None:
        """Fails when a watch grant lives as long as the channel waits. The worker ends
        the call at the grant's expiry on its own clock, so its `timeout` for a slow
        server would then leave as the channel's deadline passed and read as no answer."""
        seen: list = []
        grant_seconds = 10  # the channel's deadline at the default live read timeout
        channel = self._channel(self._watch_worker(seen), grant_seconds=grant_seconds)
        await self._watch(channel)
        [(request, _)] = seen
        claims = jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            options={"verify_signature": False},
        )
        self.assertEqual(claims["exp"] - claims["iat"], grant_seconds - 1 - _CLOCK_SKEW_S)

    async def test_only_a_call_the_worker_did_not_answer_is_unanswered(self) -> None:
        """Fails when a `timeout` or `unavailable` the worker answered (its 504 and 5xx,
        which most often name one account's server) reads as the worker giving no answer,
        or when the channel's deadline or a failed connection reads as an answer."""
        for status, reason in ((504, "timeout"), (503, "unavailable"), (500, "unavailable")):
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda request, s=status: httpx.Response(s))
                with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$") as refused:
                    await self._watch(self._channel(transport))
                self.assertFalse(refused.exception.unanswered)
        silences = (
            (TimeoutError(), "timeout"),  # the channel's deadline
            (httpx.ReadTimeout("no reply"), "timeout"),
            (httpx.ConnectError("no connection"), "unavailable"),
        )
        for silence, reason in silences:
            with self.subTest(silence=type(silence).__name__):

                def silent(request: httpx.Request, error: Exception = silence) -> httpx.Response:
                    raise error

                with self.assertRaisesRegex(WorkerReadRefused, f"^{reason}$") as refused:
                    await self._watch(self._channel(httpx.MockTransport(silent)))
                self.assertTrue(refused.exception.unanswered)

    def test_cannot_disable_tls_peer_verification(self) -> None:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.check_hostname = False
        with self.assertRaisesRegex(ValueError, "TLS verification is required"):
            self._channel(tls=tls)


class TestLiveGrantLifetime(unittest.TestCase):
    def test_a_live_grant_outlasts_the_read_across_a_second_boundary(self) -> None:
        # A grant issued at 10.9 s is stamped 10; the read may run until 10.9 + timeout and
        # the worker may stamp its fetch a second ahead of Loom's clock.
        for timeout in (1.0, 2.5, 8.0):
            with self.subTest(timeout=timeout):
                expires_at = 10 + live_grant_seconds(timeout)
                self.assertLess(10.9 + timeout + _CLOCK_SKEW_S, expires_at)
