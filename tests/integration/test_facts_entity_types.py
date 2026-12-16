"""facts.list and facts.related serve the accepted type a write stored, and stop serving
it once the row that gave it is deleted, against the real tables.

A type comes only from an extraction's reply, so the test hands `memory.bulk_set` the
types an extraction would, as `memory.set_from_messages` does in process.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.identity.api.models_namespace_catalog import (  # noqa: E402
    NamespaceRegisterOntologyInput,
)
from server.identity.app.namespace_ontology import (  # noqa: E402
    handle_namespace_register_ontology,
)
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry  # noqa: E402
from server.memory.api.models_facts import FactsListInput, FactsRelatedInput  # noqa: E402
from server.memory.app.bulk_set import handle_memory_bulk_set  # noqa: E402
from server.memory.app.facts import handle_facts_list, handle_facts_related  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

AGENT = "facts-entity-types-test"


@pytest.fixture(autouse=True)
async def _ch_client_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _entry(key: str, value: str) -> _BulkSetEntry:
    return _BulkSetEntry(
        memory_key=key,
        value=value,
        entities=["billing api", "ledger"],
        relations=[("billing api", "depends_on", "ledger")],
    )


async def _subject_type(org: str, ns: str, want: str) -> str:
    """The `subject_type` of the stored triple, read until it is `want` or 5 s pass: the
    projections insert asynchronously."""
    got = None
    for _ in range(25):
        out = await handle_facts_list(
            FactsListInput(org=org, namespace=ns, subject="billing api", limit=10)
        )
        got = out.rows[0].subject_type if out.rows else None
        if got == want:
            break
        await asyncio.sleep(0.2)
    return str(got)


async def test_the_facts_reads_serve_a_live_rows_type_only() -> None:
    org = unique_org("facts-types")
    ns = f"types-{uuid.uuid4().hex[:8]}"
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=ns, kind="entity_type", name="service", status="accepted"
        )
    )
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org, namespace=ns, agent=AGENT, entries=[_entry("typed", "billing api uses ledger")]
        ),
        entity_types={"typed": {"billing api": "service"}},
    )
    # A second row states the same fact with no type, so the fact outlives the first row.
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org,
            namespace=ns,
            agent=AGENT,
            entries=[_entry("plain", "billing api reads from ledger")],
        )
    )
    assert await _subject_type(org, ns, "service") == "service"
    out = await handle_facts_list(
        FactsListInput(org=org, namespace=ns, subject="billing api", limit=10)
    )
    assert {(r.subject_type, r.object_type) for r in out.rows} == {("service", "")}
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api")
    )
    assert related.entity_type == "service"

    # Contract: the typed row goes, its vote with it, and the fact stays on the other row.
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=ns, agent=AGENT, memory_key="typed")
    )
    assert await _subject_type(org, ns, "") == ""
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api")
    )
    assert related.entity_type == ""
