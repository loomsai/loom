import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from server.knowledge.domain.mcp_worker_source import (
    WORKER_REGISTRATION,
    WorkerSourceRefused,
    decode_worker_source,
    encode_worker_source,
    known_identity,
    known_uuid,
    positive_int,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    WorkerSourceHistory,
)
from server.knowledge.store.sources import _raw_columns, get_source

ITEMS = [{"type": "resource", "id": "urn:resource:Résumé"}]


def _history(config: dict, items: list = ITEMS) -> WorkerSourceHistory:
    """The raw columns a worker-aware build stores for this registration."""
    raw = json.dumps({WORKER_REGISTRATION: json.dumps(config)})
    return WorkerSourceHistory("", "mcp", raw, json.dumps(items), "")


class TestWorkerSource(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        connection = str(uuid4())
        self.config = {
            "version": 1,
            "worker_id": str(uuid4()),
            "profile_digest": "a" * 64,
            "owner_connection_id": connection,
            "owner_connection_generation": 3,
            "approval_generation": 2,
            "selection_generation": 4,
            "mode": "selected_refresh",
            "reader_policy": "current_team_access",
            "interval_seconds": 300,
        }
        self.source = KnowledgeSource(
            org="org",
            namespace="team",
            name="source",
            kind="mcp",
            source_id=str(uuid4()),
            access=MIRRORED_ACCESS,
            credential_mode="worker",
            owner_subject="alice",
            connection_id=connection,
            worker_history=_history(self.config),
        )

    def test_preserves_exact_selection_and_opaque_worker_connection(self) -> None:
        config, [document] = decode_worker_source(self.source)
        self.assertEqual(document.id, "urn:resource:Résumé")
        self.assertEqual(str(config.owner_connection_id), self.source.connection_id)
        self.assertEqual(config.selection_generation, 4)

    def test_never_interprets_older_or_inactive_authority(self) -> None:
        cases = (
            {"worker_history": _history({**self.config, "version": 2})},
            {"worker_history": None},
            {"kind": "linear"},
            {"credential_mode": "connected"},
            {"credential_enc": "legacy"},
            {"access": "namespace"},
            {"connection_id": str(uuid4())},
            {"active": False},
            {"pending_delete": True},
            {"approval_enc": "sealed"},
            {"registrant_subject": "admin"},
            {"crawl_generation": "1"},
            {"crawl_customer_id": "customer"},
            {"crawl_credential_hash": "hash"},
        )
        for fields in cases:
            with self.subTest(fields=tuple(fields)), self.assertRaises(WorkerSourceRefused):
                decode_worker_source(replace(self.source, **fields))

    def test_rejects_credential_data_ambiguous_modes_and_duplicate_selection(self) -> None:
        cases = ({"credential": "value"}, {"mode": "live"}, {"owner_connection_generation": "3"})
        for fields in cases:
            config = {**self.config, **fields}
            with self.subTest(fields=tuple(fields)), self.assertRaises(WorkerSourceRefused):
                decode_worker_source(replace(self.source, worker_history=_history(config)))
        repeated = _history(self.config, ITEMS * 2)
        with self.assertRaises(WorkerSourceRefused):
            decode_worker_source(replace(self.source, worker_history=repeated))

    async def test_a_stored_worker_row_decodes_from_its_raw_history(self) -> None:
        # This build writes no active worker row, so the row is the one a worker-aware
        # build stores; reading it keeps the raw bytes, and the live read decodes them.
        client = AsyncMock()
        client.query_one.return_value = {
            "org": self.source.org,
            "namespace": self.source.namespace,
            "name": self.source.name,
            "source_id": self.source.source_id,
            "kind": "",
            "source_kind": "mcp",
            "credential_mode": "worker",
            "access": MIRRORED_ACCESS,
            "owner_subject": self.source.owner_subject,
            "connection_id": self.source.connection_id,
            "config_json": _history(self.config).config_json,
            "items_json": json.dumps(ITEMS),
            "active": True,
            "pending_delete": False,
        }
        source = await get_source(
            self.source.org, self.source.namespace, self.source.name, ch=client
        )
        assert source is not None and source.config == {} and source.items == []
        assert decode_worker_source(source) == decode_worker_source(self.source)
        assert client.query_one.await_args.kwargs["params"] == {
            "org": self.source.org,
            "ns": self.source.namespace,
            "name": self.source.name,
        }

    def _encode(self, **fields) -> KnowledgeSource:
        config, selected = decode_worker_source(self.source)
        arguments = {
            "org": self.source.org,
            "namespace": self.source.namespace,
            "name": self.source.name,
            "source_id": UUID(self.source.source_id),
            "owner": self.source.owner_subject,
            "config": config,
            "selection": selected,
        }
        return encode_worker_source(**{**arguments, **fields})

    def test_registration_roundtrip_preserves_identity_without_credential_fields(self) -> None:
        row = self._encode()
        self.assertEqual(decode_worker_source(row), decode_worker_source(self.source))
        self.assertEqual(row.source_id, self.source.source_id)
        self.assertEqual(row.connection_id, self.source.connection_id)
        self.assertEqual((row.credential_enc, row.secret_enc), ("", ""))
        self.assertEqual(row.created_by, row.owner_subject)
        # The registration lives only in the raw history, as a stored worker row holds it.
        self.assertEqual((row.config, row.items), ({}, []))

    async def test_an_encoded_registration_decodes_after_a_store_write_and_read(self) -> None:
        row = self._encode()
        history = row.worker_history
        assert history is not None
        # The writer stores a worker row's history bytes unchanged (only inactive rows).
        columns = _raw_columns(replace(row, active=False))
        self.assertEqual(
            columns,
            {
                "kind": history.legacy_kind,
                "source_kind": history.source_kind,
                "config_json": history.config_json,
                "items_json": history.items_json,
                "options_json": history.options_json,
            },
        )
        client = AsyncMock()
        client.query_one.return_value = {
            **columns,
            "org": row.org,
            "namespace": row.namespace,
            "name": row.name,
            "source_id": row.source_id,
            "credential_mode": row.credential_mode,
            "access": row.access,
            "owner_subject": row.owner_subject,
            "connection_id": row.connection_id,
            "active": True,
            "pending_delete": False,
        }
        stored = await get_source(row.org, row.namespace, row.name, ch=client)
        assert stored is not None
        self.assertEqual(stored.worker_history, history)
        self.assertEqual(decode_worker_source(stored), decode_worker_source(row))

    def test_encoding_refuses_an_unowned_or_ambiguous_registration(self) -> None:
        _, selected = decode_worker_source(self.source)
        for fields in (
            {"owner": "-"},
            {"owner": ""},
            {"owner": " alice"},
            {"org": "-"},
            {"namespace": ""},
            {"name": ""},
            {"source_id": UUID(int=0)},
            {"selection": selected * 2},
            {"selection": ()},
        ):
            with self.subTest(fields=tuple(fields)), self.assertRaises(WorkerSourceRefused):
                self._encode(**fields)


def test_authority_values_are_known_only_when_named_and_nonzero() -> None:
    assert known_identity("alice")
    for value in ("", "-", " alice", "alice ", None):
        assert not known_identity(value)  # type: ignore[arg-type]
    assert known_uuid(uuid4())
    assert not known_uuid(UUID(int=0)) and not known_uuid("00000000")  # type: ignore[arg-type]
    assert positive_int(1)
    for value in (0, -1, True, 1.0):
        assert not positive_int(value)  # type: ignore[arg-type]
