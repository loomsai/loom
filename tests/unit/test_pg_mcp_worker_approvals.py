import unittest
from typing import get_args
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin


class TestWorkerApprovals(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(approvals.pg, "enabled", return_value=True))
        self.key = approvals.ApprovalKey("org", "team", UUID(int=2), "a" * 64)
        self.origin = WriteOrigin("agent", "-", "alice", "asserted")
        self.conn = Mock(is_in_transaction=Mock(return_value=True), fetchrow=AsyncMock())

    async def test_approval_is_locked_and_scoped_to_one_exact_profile(self) -> None:
        self.conn.fetchrow.return_value = {
            "generation": 3,
            "modes": approvals.LIVE,
            "team_access": False,
            "active": True,
        }
        entry = await approvals.current_on(self.conn, self.key, lock=True)
        self.assertEqual(entry, approvals.WorkerApproval(3, approvals.LIVE, False, True))
        query, *args = self.conn.fetchrow.await_args.args
        self.assertIn(
            "org = $1 AND namespace = $2 AND worker_id = $3 AND profile_digest = $4", query
        )
        self.assertTrue(query.endswith(" FOR SHARE NOWAIT"))
        self.assertEqual(tuple(args), self.key.arguments())

    async def test_stale_approval_cannot_write_or_reuse_generation(self) -> None:
        self.conn.fetchrow.return_value = None
        outcome = await approvals.replace_on(
            self.conn,
            self.key,
            expected_generation=4,
            modes=0,
            team_access=False,
            origin=self.origin,
        )
        self.assertIsNone(outcome)
        query, *args = self.conn.fetchrow.await_args.args
        self.assertIn("AND generation = $11", query)
        self.assertIn("nextval('loom.mcp_worker_approval_generations')", query)
        self.assertEqual(args[-1], 4)

    async def test_a_new_approval_cannot_overwrite_an_existing_scope(self) -> None:
        self.conn.fetchrow.return_value = None
        self.assertIsNone(
            await approvals.replace_on(
                self.conn,
                self.key,
                expected_generation=0,
                modes=approvals.LIVE,
                team_access=True,
                origin=self.origin,
            )
        )
        query, *_ = self.conn.fetchrow.await_args.args
        self.assertIn("ON CONFLICT (org, namespace, worker_id, profile_digest) DO NOTHING", query)

    async def test_invalid_or_untransactional_change_never_queries_the_store(self) -> None:
        self.assertIsNone(
            await approvals.replace_on(
                self.conn,
                self.key,
                expected_generation=1,
                modes=0,
                team_access=True,
                origin=self.origin,
            )
        )
        self.conn.is_in_transaction.return_value = False
        with self.assertRaises(RuntimeError):
            await approvals.current_on(self.conn, self.key, lock=True)
        self.conn.fetchrow.assert_not_awaited()

    async def test_a_page_reads_after_the_cursor_in_key_order(self) -> None:
        keys = ((UUID(int=2), "a" * 64), (UUID(int=3), "b" * 64))
        row = {"worker_id": UUID(int=3), "profile_digest": "b" * 64, "generation": 7}
        row |= {"modes": approvals.SNAPSHOT, "team_access": False, "active": True}
        after = (UUID(int=1), "f" * 64)
        with patch.object(approvals.pg, "fetch", AsyncMock(return_value=[row])) as fetch:
            found = await approvals.page_after(
                "org", "team", after=after, provisioned=keys, limit=2
            )
        expected = approvals.WorkerApproval(7, approvals.SNAPSHOT, False, True)
        self.assertEqual(found, {keys[1]: expected})
        query, *args = fetch.await_args.args
        self.assertIn("WHERE org = $1 AND namespace = $2", query)
        self.assertIn("(worker_id, profile_digest) > ($3::uuid, $4::text)", query)
        self.assertIn("ORDER BY worker_id, profile_digest", query)
        self.assertEqual(
            args,
            ["org", "team", *after, [UUID(int=2), UUID(int=3)], ["a" * 64, "b" * 64], 3],
        )

    async def test_a_page_is_bounded(self) -> None:
        key = (UUID(int=2), "a" * 64)
        with patch.object(approvals.pg, "fetch", AsyncMock()) as fetch:
            for provisioned, limit in (
                ((key, key), 2),
                (tuple((UUID(int=i), "a" * 64) for i in range(51)), 50),
                ((), 0),
                ((), 51),
            ):
                with self.assertRaises(ValueError):
                    await approvals.page_after(
                        "org", "team", after=None, provisioned=provisioned, limit=limit
                    )
            fetch.assert_not_awaited()

    async def test_a_member_page_reads_after_the_cursor_with_the_callers_account(
        self,
    ) -> None:
        keys = ((UUID(int=2), "a" * 64), (UUID(int=3), "b" * 64))
        linked = {"worker_id": UUID(int=2), "profile_digest": "a" * 64, "modes": approvals.LIVE}
        linked |= {"team_access": True, "connection_id": UUID(int=9)}
        linked |= {"connection_generation": 2**53 + 1, "account_active": True}
        bare = linked | {"worker_id": UUID(int=3), "profile_digest": "b" * 64}
        bare |= {"connection_id": None, "connection_generation": None, "account_active": None}
        after = (UUID(int=1), "f" * 64)
        with patch.object(approvals.pg, "fetch", AsyncMock(return_value=[linked, bare])) as fetch:
            found = await approvals.member_page("org", "team", "alice", after=after, limit=3)
        account = approvals.MemberAccount(UUID(int=9), 2**53 + 1, True)
        self.assertEqual(
            found,
            {
                keys[0]: approvals.MemberApproval(approvals.LIVE, True, account),
                keys[1]: approvals.MemberApproval(approvals.LIVE, True, None),
            },
        )
        _, *args = fetch.await_args.args
        self.assertEqual(args, ["org", "team", "alice", *after, 3])
        with patch.object(approvals.pg, "fetch", AsyncMock(return_value=[])) as fetch:
            self.assertEqual(
                await approvals.member_page("org", "team", "alice", after=None, limit=50), {}
            )
        _, *args = fetch.await_args.args
        self.assertEqual(args, ["org", "team", "alice", None, None, 50])

    async def test_a_member_page_is_bounded(self) -> None:
        with patch.object(approvals.pg, "fetch", AsyncMock()) as fetch:
            for limit in (0, 51):
                with self.assertRaises(ValueError):
                    await approvals.member_page("org", "team", "alice", after=None, limit=limit)
            fetch.assert_not_awaited()


def test_every_worker_mode_has_its_own_approval_bit() -> None:
    bits = approvals.MODE_BITS
    assert set(bits) == set(get_args(WorkerMode.__value__))
    assert len(set(bits.values())) == len(bits)
