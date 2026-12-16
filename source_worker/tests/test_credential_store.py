import asyncio
import json
import time
import unittest
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
from loom_source_worker.credential_store import VaultCredentialStore
from loom_source_worker.protocol import ConnectionBinding
from loom_source_worker.read_service import ReadFailure
from pydantic import SecretStr


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


class _TrickleBody(httpx.AsyncByteStream):
    """Each chunk arrives inside httpx's per-read timeout; the whole reply does not."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.4)
            yield b" "


class TestCredentialStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.binding = ConnectionBinding(
            worker_id=uuid4(),
            org="one",
            owner="alice",
            connection_id=uuid4(),
            generation=2,
            profile_digest="a" * 64,
        )
        self.seen: list[httpx.Request] = []
        self.status = 200
        self.body_override: bytes | None = None
        self.record = {
            "binding": self.binding.model_dump(mode="json"),
            "state": "active",
            "auth": "bearer",
            "audience": "https://source.example.test/mcp",
            "token": "synthetic-source",
            "expires_at": int(time.time()) + 60,
        }
        self.metadata = {"version": 2, "destroyed": False, "deletion_time": ""}

    async def _reply(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        body = self.body_override
        if body is None:
            body = json.dumps({"data": {"data": self.record, "metadata": self.metadata}}).encode()
        return httpx.Response(
            self.status,
            headers={"Location": "https://other.example.test"},
            stream=_Body(body),
        )

    def _store(self, origin: str = "https://backend.example.test") -> VaultCredentialStore:
        return VaultCredentialStore(
            origin=origin,
            mount="loom-sources",
            worker_id=self.binding.worker_id,
            token=lambda: SecretStr("synthetic-backend"),
            timeout_seconds=1,
            _transport=httpx.MockTransport(self._reply),
        )

    async def test_a_trickled_reply_ends_at_the_lookup_deadline(self) -> None:
        async def trickle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_TrickleBody())

        store = VaultCredentialStore(
            origin="https://backend.example.test",
            mount="loom-sources",
            worker_id=self.binding.worker_id,
            token=lambda: SecretStr("synthetic-backend"),
            timeout_seconds=1,
            _transport=httpx.MockTransport(trickle),
        )
        self.addAsyncCleanup(store.aclose)
        started = asyncio.get_running_loop().time()
        with self.assertRaisesRegex(ReadFailure, "^timeout$"):
            await store.get(self.binding.connection_id)
        self.assertLess(asyncio.get_running_loop().time() - started, 2)

    async def test_a_revoked_record_is_denied(self) -> None:
        self.record = {**self.record, "state": "revoked"}
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await store.get(self.binding.connection_id)

    async def test_an_anonymous_record_with_bearer_fields_is_denied(self) -> None:
        anonymous = {k: v for k, v in self.record.items() if k not in {"audience", "token"}}
        anonymous = {**anonymous, "auth": "anonymous"}
        anonymous.pop("expires_at")
        for extra in (
            {"token": "synthetic"},
            {"audience": "https://a.example.test"},
            {"expires_at": 9},
        ):
            with self.subTest(extra=extra):
                self.record = {**anonymous, **extra}
                store = self._store()
                self.addAsyncCleanup(store.aclose)
                with self.assertRaisesRegex(ReadFailure, "^denied$"):
                    await store.get(self.binding.connection_id)

    async def test_a_bearer_record_without_its_token_or_audience_reconnects(self) -> None:
        complete = self.record
        for missing in ("token", "audience"):
            with self.subTest(missing=missing):
                self.record = {k: v for k, v in complete.items() if k != missing}
                store = self._store()
                self.addAsyncCleanup(store.aclose)
                with self.assertRaisesRegex(ReadFailure, "^reconnect$"):
                    await store.get(self.binding.connection_id)

    async def test_a_record_declares_an_optional_resource_realm(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        self.assertIsNone((await store.get(self.binding.connection_id)).resource_realm)
        for realm in ("w", "tenant:Acme-01/workspace~7", "!" + "~" * 254):
            with self.subTest(realm=realm):
                self.record = {**self.record, "resource_realm": realm}
                credential = await store.get(self.binding.connection_id)
                self.assertEqual(credential.resource_realm, realm)

    async def test_a_record_with_an_invalid_resource_realm_is_unavailable(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        for realm in ("", "a" * 256, "two words", "tab\there", "line\n", "é", "\x00", 7):
            with self.subTest(realm=realm):
                self.record = {**self.record, "resource_realm": realm}
                with self.assertRaisesRegex(ReadFailure, "^unavailable$"):
                    await store.get(self.binding.connection_id)

    async def test_a_version_due_for_automatic_deletion_is_still_live(self) -> None:
        self.metadata = {**self.metadata, "deletion_time": "2999-01-01T00:00:00.123456789Z"}
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        credential = await store.get(self.binding.connection_id)
        self.assertEqual(credential.binding, self.binding)

    async def test_reads_only_configured_worker_and_exact_connection_path(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        credential = await store.get(self.binding.connection_id)
        self.assertEqual(credential.binding, self.binding)
        self.assertNotIn("synthetic-source", repr(credential))
        [request] = self.seen
        self.assertEqual(request.headers["X-Vault-Token"], "synthetic-backend")
        pool = f"/v1/loom-sources/data/{self.binding.worker_id}"
        self.assertEqual(request.url.path, f"{pool}/{self.binding.connection_id}")
        self.assertEqual(request.url.host, "backend.example.test")
        self.assertNotIn("synthetic-source", str(request.url))

    async def test_refuses_old_versions_mismatched_ids_and_deletion(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        past = "2000-01-01T00:00:00.000000000Z"
        # A mismatched version is denied; a deleted one reconnects, as Vault's 404 does;
        # an unreadable deletion time is a backend fault.
        for metadata_patch, expected in (
            ({"version": 3}, "denied"),
            ({"destroyed": True}, "reconnect"),
            ({"deletion_time": past}, "reconnect"),
            ({"deletion_time": "not a time"}, "unavailable"),
            ({"deletion_time": "2999-01-01T00:00:00.123456789"}, "unavailable"),
        ):
            original = self.metadata
            self.metadata = {**original, **metadata_patch}
            with self.assertRaisesRegex(ReadFailure, f"^{expected}$"):
                await store.get(self.binding.connection_id)
            self.metadata = original
        with self.assertRaisesRegex(ReadFailure, "^denied$"):
            await store.get(uuid4())

    async def test_expired_token_reconnects_and_backend_refusals_are_unavailable(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        self.record["expires_at"] = int(time.time()) - 1
        with self.assertRaisesRegex(ReadFailure, "^reconnect$"):
            await store.get(self.binding.connection_id)
        statuses = (
            (401, "unavailable"),
            (403, "unavailable"),
            (404, "reconnect"),
            (503, "unavailable"),
        )
        for status, expected in statuses:
            self.status = status
            with self.assertRaisesRegex(ReadFailure, f"^{expected}$"):
                await store.get(self.binding.connection_id)

    async def test_rejects_redirect_or_unbounded_secret_envelope(self) -> None:
        store = self._store()
        self.addAsyncCleanup(store.aclose)
        self.status = 302
        with self.assertRaisesRegex(ReadFailure, "^unavailable$"):
            await store.get(self.binding.connection_id)
        self.assertEqual(len(self.seen), 1)
        self.status = 200
        self.body_override = b" " * 32_769
        with self.assertRaisesRegex(ReadFailure, "^unavailable$"):
            await store.get(self.binding.connection_id)

    def test_requires_exact_tls_origin_without_auth_or_query(self) -> None:
        for origin in (
            "http://backend.example.test",
            "https://privileged@backend.example.test",
            "https://backend.example.test/prefix",
            "https://backend.example.test?scope=other",
            "https://backend.example.test/",
            "https://backend.example.test:443",
        ):
            with self.assertRaisesRegex(ValueError, "invalid credential backend"):
                self._store(origin)
