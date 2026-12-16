import json
import time
import unittest
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker.protocol import (
    AccountBinding,
    AccountGrant,
    ConnectionBinding,
    ReadBinding,
    ReadGrant,
    ReadGrantRefused,
    WatchGrant,
    issue_account_grant,
    issue_read_grant,
    issue_watch_grant,
    verify_account_grant,
    verify_read_grant,
    verify_watch_grant,
)


class TestReadGrant(unittest.TestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.binding = ReadBinding(
            worker_id=uuid4(),
            org="org",
            namespace="collection",
            source_id=uuid4(),
            selection_generation=5,
            requester="alice",
            connection_id=uuid4(),
            connection_generation=3,
            profile_digest="a" * 64,
            resource_id="urn:document:Résumé",
        )
        self.grant = ReadGrant(request_id=uuid4(), operation="live", binding=self.binding)

    def _verify(self, token: str) -> tuple[ReadGrant, int]:
        return verify_read_grant(
            token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
        )

    def _issue(self) -> str:
        return issue_read_grant(self.grant, issuer="loom", key=self.key, lifetime_seconds=20)

    def _sign(self, **claims: object) -> str:
        issued_at = int(time.time())
        return jwt.encode(
            {
                "iss": "loom",
                "aud": f"urn:loom:source-worker:{self.binding.worker_id}",
                "iat": issued_at,
                "exp": issued_at + 20,
                "grant": self.grant.model_dump(mode="json"),
                **claims,
            },
            self.key,
            algorithm="EdDSA",
        )

    def test_bounds_a_resource_identity_at_2048_utf8_bytes(self) -> None:
        fits = "\u00e9" * 1024  # 2,048 bytes
        binding = ReadBinding.model_validate({**self.binding.model_dump(), "resource_id": fits})
        fitting = self.grant.model_copy(update={"binding": binding})
        token = issue_read_grant(fitting, issuer="loom", key=self.key, lifetime_seconds=20)
        self.assertEqual(self._verify(token)[0].binding.resource_id, fits)
        wide = "\u00e9" * 1025  # 1,025 characters, 2,050 bytes
        with self.assertRaises(ValueError):
            ReadBinding.model_validate({**self.binding.model_dump(), "resource_id": wide})
        grant = self.grant.model_dump(mode="json")
        grant["binding"]["resource_id"] = wide
        with self.assertRaises(ReadGrantRefused):
            self._verify(self._sign(grant=grant))

    def test_preserves_exact_selection_and_binding(self) -> None:
        actual, _ = self._verify(self._issue())
        self.assertEqual(actual, self.grant)

    def test_rejects_unsigned_or_another_worker_or_signer(self) -> None:
        alien_key = Ed25519PrivateKey.generate()
        for token in (
            jwt.encode({"grant": self.grant.model_dump(mode="json")}, "", algorithm="none"),
            self._sign(aud="urn:loom:source-worker:other"),
            issue_read_grant(self.grant, issuer="loom", key=alien_key, lifetime_seconds=20),
            self._sign(iss="another-loom"),
            self._sign(aud=[f"urn:loom:source-worker:{self.binding.worker_id}"]),
        ):
            with self.assertRaises(ReadGrantRefused):
                self._verify(token)

    def test_refuses_expired_future_and_long_lived_claims(self) -> None:
        now = int(time.time())
        cases = ({"exp": now - 1}, {"iat": now + 3}, {"exp": now + 90}, {"exp": str(now + 5)})
        for claims in cases:
            with self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(**claims))

    def test_refuses_a_grant_at_its_expiry(self) -> None:
        now = int(time.time())
        with self.assertRaises(ReadGrantRefused):
            self._verify(self._sign(iat=now - 20, exp=now))

    def test_accepts_a_grant_from_an_issuer_clock_slightly_ahead(self) -> None:
        now = int(time.time())
        actual, _ = self._verify(self._sign(iat=now + 1, exp=now + 21))
        self.assertEqual(actual, self.grant)

    def test_refuses_credential_or_coerced_generation_in_signed_payload(self) -> None:
        unsigned = self.grant.model_dump(mode="json")
        cases = (
            {"credential": "arbitrary"},
            {"selection_generation": "5"},
            {"connection_generation": True},
        )
        for overrides in cases:
            with self.assertRaises(ReadGrantRefused):
                binding = {**unsigned["binding"], **overrides}
                self._verify(self._sign(grant={**unsigned, "binding": binding}))

    def test_credential_can_only_resolve_for_the_exact_requester_and_generation(self) -> None:
        connection = ConnectionBinding(
            worker_id=self.binding.worker_id,
            org=self.binding.org,
            owner=self.binding.requester,
            connection_id=self.binding.connection_id,
            generation=self.binding.connection_generation,
            profile_digest=self.binding.profile_digest,
        )
        connection.authorize(self.grant)
        variants = (
            {"worker_id": uuid4()},
            {"org": "other"},
            {"owner": "bob"},
            {"connection_id": uuid4()},
            {"generation": 4},
            {"profile_digest": "b" * 64},
        )
        for values in variants:
            with self.subTest(fields=tuple(values)), self.assertRaises(ReadGrantRefused):
                connection.model_copy(update=values).authorize(self.grant)


class TestAccountGrant(unittest.TestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.binding = AccountBinding(
            worker_id=uuid4(),
            org="org",
            namespace="collection",
            requester="alice",
            connection_id=uuid4(),
            connection_generation=3,
            profile_digest="a" * 64,
        )
        self.grant = AccountGrant(
            request_id=uuid4(),
            operation="search",
            binding=self.binding,
            query="R\u00e9sum\u00e9 2",
            cursor="page-2",
        )

    def _verify(self, token: str) -> tuple[AccountGrant, int]:
        return verify_account_grant(
            token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
        )

    def _sign(self, **claims: object) -> str:
        issued_at = int(time.time())
        return jwt.encode(
            {
                "iss": "loom",
                "aud": f"urn:loom:source-worker:{self.binding.worker_id}",
                "iat": issued_at,
                "exp": issued_at + 20,
                "grant": self.grant.model_dump(mode="json"),
                **claims,
            },
            self.key,
            algorithm="EdDSA",
        )

    def test_round_trips_the_operation_the_account_the_query_and_the_cursor(self) -> None:
        token = issue_account_grant(self.grant, issuer="loom", key=self.key, lifetime_seconds=20)
        actual, expires_at = self._verify(token)
        self.assertEqual(actual, self.grant)
        self.assertLessEqual(expires_at - int(time.time()), 20)
        listing = AccountGrant(
            request_id=uuid4(), operation="list", binding=self.binding, query="", cursor=None
        )
        token = issue_account_grant(listing, issuer="loom", key=self.key, lifetime_seconds=1)
        self.assertEqual(self._verify(token)[0], listing)

    def test_the_operations_include_capabilities_which_carries_no_query_and_no_cursor(
        self,
    ) -> None:
        asked = AccountGrant(
            request_id=uuid4(),
            operation="capabilities",
            binding=self.binding,
            query="",
            cursor=None,
        )
        token = issue_account_grant(asked, issuer="loom", key=self.key, lifetime_seconds=20)
        self.assertEqual(self._verify(token)[0], asked)
        for fields in ({"query": "alpha"}, {"cursor": "page-2"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                AccountGrant.model_validate(asked.model_dump() | fields)

    def test_refuses_a_lifetime_outside_its_bound(self) -> None:
        for lifetime in (0, 31, 5.0, True):
            with self.subTest(lifetime=lifetime), self.assertRaises(ValueError):
                issue_account_grant(
                    self.grant,
                    issuer="loom",
                    key=self.key,
                    lifetime_seconds=lifetime,  # type: ignore[arg-type]
                )
        now = int(time.time())
        for claims in ({"exp": now - 1}, {"iat": now + 3}, {"exp": now + 90}, {"iat": now + 20}):
            with self.subTest(claims=claims), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(**claims))

    def test_refuses_another_audience_signer_issuer_or_worker(self) -> None:
        other = uuid4()
        elsewhere = self.grant.model_dump(mode="json")
        elsewhere["binding"]["worker_id"] = str(other)
        alien_key = Ed25519PrivateKey.generate()
        for token in (
            self._sign(aud="urn:loom:source-worker:other"),
            self._sign(aud=f"urn:loom:source-worker:{self.binding.worker_id}:enrollment"),
            self._sign(iss="another-loom"),
            issue_account_grant(self.grant, issuer="loom", key=alien_key, lifetime_seconds=20),
            # Signed for this worker's audience, bound to another worker.
            self._sign(grant=elsewhere),
        ):
            with self.assertRaises(ReadGrantRefused):
                self._verify(token)
        # A grant issued for another worker carries that worker's audience.
        bound_elsewhere = self.grant.model_copy(
            update={"binding": self.binding.model_copy(update={"worker_id": other})}
        )
        token = issue_account_grant(
            bound_elsewhere, issuer="loom", key=self.key, lifetime_seconds=20
        )
        with self.assertRaises(ReadGrantRefused):
            self._verify(token)

    def test_refuses_a_signed_form_over_the_byte_bound(self) -> None:
        # Inside the query's and the cursor's own bounds, yet long once escaped and signed.
        wide = self.grant.model_copy(update={"query": "\u00e9" * 2000, "cursor": "\u00e9" * 1024})
        AccountGrant.model_validate(wide.model_dump())
        with self.assertRaises(ValueError):
            issue_account_grant(wide, issuer="loom", key=self.key, lifetime_seconds=20)
        with self.assertRaises(ReadGrantRefused):
            self._verify(self._sign(grant=wide.model_dump(mode="json")))

    def test_each_kind_of_grant_fails_the_other_kinds_verification(self) -> None:
        read = ReadGrant(
            request_id=uuid4(),
            operation="live",
            binding=ReadBinding(
                **self.binding.model_dump(),
                source_id=uuid4(),
                selection_generation=1,
                resource_id="urn:fixture:doc",
            ),
        )
        read_token = issue_read_grant(read, issuer="loom", key=self.key, lifetime_seconds=20)
        with self.assertRaises(ReadGrantRefused):
            self._verify(read_token)
        token = issue_account_grant(self.grant, issuer="loom", key=self.key, lifetime_seconds=20)
        with self.assertRaises(ReadGrantRefused):
            verify_read_grant(
                token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
            )
        for extra in ({"source_id": str(uuid4())}, {"resource_id": "urn:fixture:doc"}):
            grant = self.grant.model_dump(mode="json")
            grant["binding"].update(extra)
            with self.subTest(extra=tuple(extra)), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(grant=grant))

    def test_a_record_authorizes_only_its_own_account(self) -> None:
        connection = ConnectionBinding(
            worker_id=self.binding.worker_id,
            org=self.binding.org,
            owner=self.binding.requester,
            connection_id=self.binding.connection_id,
            generation=self.binding.connection_generation,
            profile_digest=self.binding.profile_digest,
        )
        connection.authorize(self.grant)
        variants = (
            {"worker_id": uuid4()},
            {"org": "other"},
            {"owner": "bob"},
            {"connection_id": uuid4()},
            {"generation": 4},
            {"profile_digest": "b" * 64},
        )
        for values in variants:
            with self.subTest(fields=tuple(values)), self.assertRaises(ReadGrantRefused):
                connection.model_copy(update=values).authorize(self.grant)


class TestWatchGrant(unittest.TestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.binding = AccountBinding(
            worker_id=uuid4(),
            org="org",
            namespace="collection",
            requester="alice",
            connection_id=uuid4(),
            connection_generation=3,
            profile_digest="a" * 64,
        )
        self.grant = WatchGrant(
            request_id=uuid4(),
            operation="watch",
            binding=self.binding,
            source_id=uuid4(),
            selection_generation=7,
            lease_seconds=3600,
            ids_sha256="c" * 64,
        )

    def _verify(self, token: str) -> tuple[WatchGrant, int]:
        return verify_watch_grant(
            token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
        )

    def _sign(self, **claims: object) -> str:
        issued_at = int(time.time())
        return jwt.encode(
            {
                "iss": "loom",
                "aud": f"urn:loom:source-worker:{self.binding.worker_id}",
                "iat": issued_at,
                "exp": issued_at + 20,
                "grant": self.grant.model_dump(mode="json"),
                **claims,
            },
            self.key,
            algorithm="EdDSA",
        )

    def test_round_trips_the_source_its_generation_the_lease_and_the_digest(self) -> None:
        token = issue_watch_grant(self.grant, issuer="loom", key=self.key, lifetime_seconds=30)
        actual, expires_at = self._verify(token)
        self.assertEqual(actual, self.grant)
        self.assertLessEqual(expires_at - int(time.time()), 30)
        shortest = self.grant.model_copy(update={"lease_seconds": 1})
        token = issue_watch_grant(shortest, issuer="loom", key=self.key, lifetime_seconds=1)
        self.assertEqual(self._verify(token)[0].lease_seconds, 1)

    def test_refuses_a_lease_a_generation_or_a_digest_outside_its_bound(self) -> None:
        fields = (
            {"lease_seconds": 0},
            {"lease_seconds": 3601},
            {"lease_seconds": 60.0},
            {"selection_generation": 0},
            {"ids_sha256": "c" * 63},
            {"ids_sha256": "C" * 64},
            {"operation": "live"},
            {"version": 2},
            {"resource_id": "urn:fixture:doc"},
        )
        for changed in fields:
            grant = self.grant.model_dump(mode="json") | changed
            with self.subTest(fields=changed), self.assertRaises(ValueError):
                WatchGrant.model_validate_json(json.dumps(grant))
            with self.subTest(signed=changed), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(grant=grant))

    def test_refuses_a_lifetime_outside_its_bound(self) -> None:
        for lifetime in (0, 31, 5.0, True):
            with self.subTest(lifetime=lifetime), self.assertRaises(ValueError):
                issue_watch_grant(
                    self.grant,
                    issuer="loom",
                    key=self.key,
                    lifetime_seconds=lifetime,  # type: ignore[arg-type]
                )
        now = int(time.time())
        for claims in ({"exp": now - 1}, {"iat": now + 3}, {"exp": now + 90}, {"iat": now + 20}):
            with self.subTest(claims=claims), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(**claims))

    def test_refuses_another_audience_signer_issuer_or_worker(self) -> None:
        other = uuid4()
        elsewhere = self.grant.model_dump(mode="json")
        elsewhere["binding"]["worker_id"] = str(other)
        alien_key = Ed25519PrivateKey.generate()
        for token in (
            self._sign(aud="urn:loom:source-worker:other"),
            self._sign(aud=f"urn:loom:source-worker:{self.binding.worker_id}:enrollment"),
            self._sign(iss="another-loom"),
            issue_watch_grant(self.grant, issuer="loom", key=alien_key, lifetime_seconds=20),
            # Signed for this worker's audience, bound to another worker.
            self._sign(grant=elsewhere),
        ):
            with self.assertRaises(ReadGrantRefused):
                self._verify(token)
        # A grant issued for another worker carries that worker's audience.
        bound_elsewhere = self.grant.model_copy(
            update={"binding": self.binding.model_copy(update={"worker_id": other})}
        )
        token = issue_watch_grant(bound_elsewhere, issuer="loom", key=self.key, lifetime_seconds=20)
        with self.assertRaises(ReadGrantRefused):
            self._verify(token)

    def test_each_kind_of_grant_fails_the_other_kinds_verification(self) -> None:
        worker, key = self.binding.worker_id, self.key.public_key()
        listing = AccountGrant(
            request_id=uuid4(), operation="list", binding=self.binding, query="", cursor=None
        )
        read = ReadGrant(
            request_id=uuid4(),
            operation="live",
            binding=ReadBinding(
                **self.binding.model_dump(),
                source_id=uuid4(),
                selection_generation=1,
                resource_id="urn:fixture:doc",
            ),
        )
        for token in (
            issue_account_grant(listing, issuer="loom", key=self.key, lifetime_seconds=20),
            issue_read_grant(read, issuer="loom", key=self.key, lifetime_seconds=20),
        ):
            with self.assertRaises(ReadGrantRefused):
                self._verify(token)
        token = issue_watch_grant(self.grant, issuer="loom", key=self.key, lifetime_seconds=20)
        for verify in (verify_read_grant, verify_account_grant):
            with self.subTest(verify=verify.__name__), self.assertRaises(ReadGrantRefused):
                verify(token, issuer="loom", worker_id=worker, key=key)

    def test_a_record_authorizes_only_its_own_account(self) -> None:
        connection = ConnectionBinding(
            worker_id=self.binding.worker_id,
            org=self.binding.org,
            owner=self.binding.requester,
            connection_id=self.binding.connection_id,
            generation=self.binding.connection_generation,
            profile_digest=self.binding.profile_digest,
        )
        connection.authorize(self.grant)
        for values in ({"owner": "bob"}, {"generation": 4}, {"org": "other"}):
            with self.subTest(fields=tuple(values)), self.assertRaises(ReadGrantRefused):
                connection.model_copy(update=values).authorize(self.grant)


if __name__ == "__main__":
    unittest.main()
