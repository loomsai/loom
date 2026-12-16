import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from server.knowledge.app.mcp_worker_pg_directory import current_connection, current_enrollment
from server.knowledge.store import pg_mcp_worker_enrollment as accounts
from server.knowledge.store import pg_mcp_worker_readers as readers


class TestWorkerReaderDirectory(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(readers.pg, "enabled", return_value=True))
        self.worker, self.connection, self.source = UUID(int=2), UUID(int=3), UUID(int=4)
        self.key = readers.LinkKey("org", "team", self.source, "bob")
        self.origin = accounts.WriteOrigin("agent", "-", "bob", "asserted")

    async def test_directory_does_not_return_a_disconnected_link(self) -> None:
        with patch.object(readers, "current", AsyncMock()) as get:
            get.return_value = readers.Link(4, self.connection, 3, 2, False)
            self.assertIsNone(await current_enrollment(*self.key.parameters()))
            get.assert_awaited_once_with(self.key)

    async def test_directory_binds_connection_to_exact_org_collection_and_owner(self) -> None:
        args = ("org", "team", "bob", self.worker, self.connection)
        result = ("a" * 64, accounts.AccountState(2, True, "b" * 64))
        with patch.object(
            accounts, "current_reader_account", AsyncMock(return_value=result)
        ) as get:
            current = await current_connection(*args)
            get.assert_awaited_once_with(*args)
            self.assertIsNotNone(current)
            assert current is not None
            self.assertEqual(current.binding.owner, "bob")
            self.assertEqual(current.binding.connection_id, self.connection)

    async def test_stale_change_does_not_overwrite_a_link(self) -> None:
        conn = Mock(
            is_in_transaction=Mock(return_value=True), fetchval=AsyncMock(return_value=None)
        )
        result = await readers.set_on(
            conn,
            self.key,
            selection_generation=5,
            connection_id=self.connection,
            connection_generation=2,
            expected_link_generation=7,
            origin=self.origin,
        )
        query, *bound = conn.fetchval.await_args.args
        self.assertIsNone(result)
        self.assertIn("link_generation = $12 AND selection_generation <= $5", query)
        self.assertEqual(tuple(bound[:4]), self.key.parameters())
        self.assertEqual(bound[-1], 7)

    async def test_locked_link_read_refuses_rather_than_waits(self) -> None:
        conn = Mock(is_in_transaction=Mock(return_value=True), fetchrow=AsyncMock())
        conn.fetchrow.return_value = None
        await readers.current_on(conn, self.key, lock=True)
        query, *bound = conn.fetchrow.await_args.args
        self.assertTrue(query.endswith(" FOR SHARE NOWAIT"))
        self.assertEqual(tuple(bound), self.key.parameters())

    async def test_unlink_records_the_revoker(self) -> None:
        conn = Mock(is_in_transaction=Mock(return_value=True), fetchval=AsyncMock(return_value=8))
        revoked = await readers.revoke_on(
            conn, self.key, expected_link_generation=7, origin=self.origin
        )
        query, *bound = conn.fetchval.await_args.args
        self.assertTrue(revoked)
        self.assertIn("agent = $6, session_id = $7, actor = $8, source_class = $9", query)
        self.assertEqual(tuple(bound), (*self.key.parameters(), 7, "agent", "-", "bob", "asserted"))

    async def test_a_readers_links_are_read_by_every_spelling_folding_ascii(self) -> None:
        row = {
            "subject": "Erin@Corp.Example",
            "selection_generation": 1,
            "connection_id": self.connection,
            "connection_generation": 2,
            "link_generation": 9,
            "active": True,
        }
        conn = Mock(is_in_transaction=Mock(return_value=True), fetch=AsyncMock(return_value=[row]))
        found = await readers.active_spelled_on(
            conn,
            "org",
            "team",
            self.source,
            ["erin@corp.example", "Erin.Personal@Example.org", "ÉLODIE@Corp.example"],
        )
        query, *bound = conn.fetch.await_args.args
        self.assertEqual(found, {"Erin@Corp.Example": readers.Link(1, self.connection, 2, 9, True)})
        self.assertIn("org = $1 AND namespace = $2 AND source_id = $3 AND active", query)
        # Both sides fold ASCII letters only: the spellings in Python, the subject under
        # the "C" collation, so an accented capital stays as it is.
        self.assertIn('lower(subject COLLATE "C") = ANY($4::text[])', query)
        self.assertEqual(
            bound,
            [
                "org",
                "team",
                self.source,
                ["erin.personal@example.org", "erin@corp.example", "Élodie@corp.example"],
            ],
        )
        # Outside an authority transaction it reads nothing.
        idle = Mock(is_in_transaction=Mock(return_value=False), fetch=AsyncMock())
        with self.assertRaises(RuntimeError):
            await readers.active_spelled_on(idle, "org", "team", self.source, ["erin"])
        idle.fetch.assert_not_awaited()
