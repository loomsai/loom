import time
import unittest
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app.mcp_worker_enrollment import (
    AuthorizationBinding,
    EnrollmentChallenge,
    EnrollmentRefused,
    issue_authorization_grant,
    issue_enrollment_grant,
    verify_enrollment,
)


class TestWorkerEnrollment(unittest.TestCase):
    def setUp(self) -> None:
        now = int(time.time())
        self.key = Ed25519PrivateKey.generate()
        self.connection = uuid4()
        self.challenge = EnrollmentChallenge(
            "org",
            "alice",
            uuid4(),
            "a" * 64,
            uuid4(),
            now - 2,
            now + 30,
            "urn:loom:enroll:test",
            self.connection,
            2,
        )
        self.claims = {
            "iss": f"urn:loom:source-worker:{self.challenge.worker_id}",
            "aud": self.challenge.audience,
            "iat": now - 1,
            "exp": now + 15,
            "binding": {
                "org": self.challenge.org,
                "requester": self.challenge.requester,
                "worker_id": str(self.challenge.worker_id),
                "profile_digest": self.challenge.profile_digest,
                "nonce": str(self.challenge.nonce),
                "connection_id": str(self.connection),
                "generation": 2,
                "resource_space": "b" * 64,
            },
        }

    def _verify(self, claims, *, key=None):
        return verify_enrollment(
            self.challenge,
            jwt.encode(claims, key or self.key, algorithm="EdDSA"),
            verifier=self.key.public_key(),
        )

    def test_statement_yields_only_the_owned_opaque_connection(self) -> None:
        approved = self._verify(self.claims)
        self.assertEqual(approved.binding.connection_id, self.connection)
        self.assertEqual(approved.binding.owner, "alice")
        self.assertEqual(approved.binding.connection_generation, 2)
        self.assertEqual(approved.resource_space, "b" * 64)
        self.assertTrue(approved.active)

    def test_other_readers_workers_and_unapproved_metadata_are_refused(self) -> None:
        for field, wrong in (
            ("requester", "bob"),
            ("org", "other-org"),
            ("worker_id", str(uuid4())),
            ("profile_digest", "c" * 64),
            ("nonce", str(uuid4())),
            ("connection_id", str(uuid4())),
            ("generation", 3),
            ("generation", True),
            ("token", "synthetic-unexpected-field"),
        ):
            binding = {**self.claims["binding"], field: wrong}
            with self.subTest(field=field), self.assertRaises(EnrollmentRefused):
                self._verify({**self.claims, "binding": binding})

    def test_worker_key_audience_and_enrollment_window_are_pinned(self) -> None:
        for claims in (
            {**self.claims, "aud": "urn:loom:enroll:other"},
            {**self.claims, "exp": self.challenge.expires_at + 1},
            {**self.claims, "iat": self.challenge.issued_at - 1},
        ):
            with self.assertRaises(EnrollmentRefused):
                self._verify(claims)
        with self.assertRaises(EnrollmentRefused):
            self._verify(self.claims, key=Ed25519PrivateKey.generate())

    def test_grant_carries_exact_account_and_no_credential(self) -> None:
        token = issue_enrollment_grant(self.challenge, issuer="loom", key=self.key)
        claims = jwt.decode(
            token,
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer="loom",
            audience=self.challenge.audience,
        )
        self.assertEqual(claims["operation"], "enroll")
        self.assertEqual(
            claims["binding"],
            {
                key: value
                for key, value in self.claims["binding"].items()
                if key != "resource_space"
            },
        )
        self.assertLessEqual(claims["exp"] - claims["iat"], 30)

    def test_the_revoke_grant_carries_exactly_these_claims(self) -> None:
        """What the worker's revoke route accepts: the family's six claims and no other,
        a binding at the account's stored generation with a nonce of its own, the
        worker's enrollment audience, and a life of at most 30 seconds."""
        worker, nonce = uuid4(), uuid4()
        binding = AuthorizationBinding("org", "alice", worker, "a" * 64, nonce, self.connection, 7)
        before = int(time.time())
        token = issue_authorization_grant(binding, "authorize_revoke", issuer="loom", key=self.key)
        claims = jwt.decode(
            token,
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer="loom",
            audience=f"urn:loom:source-worker:{worker}:enrollment",
        )
        self.assertEqual(set(claims), {"iss", "aud", "iat", "exp", "operation", "binding"})
        self.assertEqual(claims["operation"], "authorize_revoke")
        self.assertEqual(
            claims["binding"],
            {
                "org": "org",
                "requester": "alice",
                "worker_id": str(worker),
                "profile_digest": "a" * 64,
                "nonce": str(nonce),
                "connection_id": str(self.connection),
                "generation": 7,
            },
        )
        self.assertGreaterEqual(claims["iat"], before)
        self.assertTrue(1 <= claims["exp"] - claims["iat"] <= 30)
        # A revocation carries no claim of a start or a finish, and names a generation.
        for own in ({"state": "s"}, {"code": "c", "key_id": "0123456789abcdef"}):
            with self.assertRaises(EnrollmentRefused):
                issue_authorization_grant(
                    binding, "authorize_revoke", issuer="loom", key=self.key, **own
                )
        unset = AuthorizationBinding("org", "alice", worker, "a" * 64, nonce, self.connection, 0)
        with self.assertRaises(EnrollmentRefused):
            issue_authorization_grant(unset, "authorize_revoke", issuer="loom", key=self.key)
        # Only a revocation names an account past its first generation.
        with self.assertRaises(EnrollmentRefused):
            issue_authorization_grant(
                binding, "authorize_start", issuer="loom", key=self.key, state="s"
            )

    def test_the_authorize_grants_carry_exactly_these_claims(self) -> None:
        """What the worker's grant check accepts: the family's six claims, with `state`
        on a start or `code` and `key_id` on a finish, a binding at generation 1, the
        worker's enrollment audience, and a life of at most 30 seconds."""
        worker, nonce = uuid4(), uuid4()
        binding = AuthorizationBinding("org", "alice", worker, "a" * 64, nonce, self.connection)
        family = {"iss", "aud", "iat", "exp", "operation", "binding"}
        cases = {
            "authorize_start": {"state": "state-value"},
            "authorize_finish": {"code": "the code", "key_id": "0123456789abcdef"},
        }
        for operation, own in cases.items():
            before = int(time.time())
            token = issue_authorization_grant(
                binding, operation, issuer="loom", key=self.key, **own
            )
            self.assertLessEqual(len(token), 8192)
            claims = jwt.decode(
                token,
                self.key.public_key(),
                algorithms=["EdDSA"],
                issuer="loom",
                audience=f"urn:loom:source-worker:{worker}:enrollment",
            )
            self.assertEqual(set(claims), family | set(own))
            self.assertEqual(claims["operation"], operation)
            self.assertEqual({name: claims[name] for name in own}, own)
            self.assertEqual(
                claims["binding"],
                {
                    "org": "org",
                    "requester": "alice",
                    "worker_id": str(worker),
                    "profile_digest": "a" * 64,
                    "nonce": str(nonce),
                    "connection_id": str(self.connection),
                    "generation": 1,
                },
            )
            self.assertGreaterEqual(claims["iat"], before)
            self.assertTrue(1 <= claims["exp"] - claims["iat"] <= 30)
        # A grant without its own claims, or with another operation's, is not issued.
        for operation, own in (
            ("authorize_start", {}),
            ("authorize_start", {"code": "c", "key_id": "0123456789abcdef"}),
            ("authorize_finish", {"code": "c"}),
            ("authorize_finish", {"state": "s"}),
        ):
            with self.assertRaises(EnrollmentRefused):
                issue_authorization_grant(binding, operation, issuer="loom", key=self.key, **own)
        # A code of the longest length a finish takes still fits the worker's grant bound.
        longest = issue_authorization_grant(
            binding,
            "authorize_finish",
            issuer="loom",
            key=self.key,
            code="c" * 2048,
            key_id="0123456789abcdef",
        )
        self.assertLessEqual(len(longest), 8192)
