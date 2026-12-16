"""The test cost, command conventions and command cost hooks send requests, and read a reply,
that the memory wire models serve."""

import json
import re
from pathlib import Path

import pytest

from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput, MemorySetInput
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.namespace_shapes import HOOK_READ_KEYS
from server.memory.domain.provenance import source_class_for
from server.operations import read_projection

_FIXTURES = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/tests/fixtures"


@pytest.mark.parametrize(
    "name", ["test-cost-wire.json", "command-flags-wire.json", "command-cost-wire.json"]
)
def test_a_row_hooks_requests_and_reply_match_the_memory_wire_models(name: str) -> None:
    """The plugin's tests hold the hooks to the fixture. A field the server renames fails
    here: the hook would get a refusal or an empty field, print no line and store nothing."""
    wire = json.loads((_FIXTURES / name).read_text())
    get, put = wire["requests"]["memory.get"], wire["requests"]["memory.set"]
    reply = wire["responses"]["memory.get"]

    assert get.keys() <= MemoryGetInput.model_fields.keys()
    asked = MemoryGetInput.model_validate(get)
    # The projection the handler resolves: a field name the reply does not have is refused.
    served = read_projection.resolve(
        MemoryGetOutput, asked.fields, always=read_projection.GET_ALWAYS
    )
    assert served is not None and reply.keys() <= served
    row = MemoryGetOutput.model_validate(reply)
    assert row.found and row.value == put["value"]

    assert put.keys() <= MemorySetInput.model_fields.keys()
    stored = MemorySetInput.model_validate(put)
    # The row names no file to the server: an empty list, where an unset one is detected.
    assert stored.files == []
    # The row names its own entities, so the entity worker asks no model for them.
    assert canonical_entities(stored.entities)
    # A class a request body may declare.
    assert source_class_for(default="asserted", requested=stored.source_class) == "external"


@pytest.mark.parametrize(
    "name", ["test-cost-wire.json", "command-flags-wire.json", "command-cost-wire.json"]
)
def test_the_audit_and_the_mentor_know_the_keys_the_prompt_hook_reads(name: str) -> None:
    """`namespace.audit` and the mentor leave the hook's reads out of their exact-key counts
    by the key each names. A key the plugin changes fails here: they would count a read in
    every session against the namespace and the session's agent."""
    wire = json.loads((_FIXTURES / name).read_text())
    key = wire["requests"]["memory.get"]["memory_key"]
    assert key == wire["requests"]["memory.set"]["memory_key"]
    # The pattern holds the whole key: a key that only contains one of the two is counted.
    assert re.search(HOOK_READ_KEYS, key)
    assert not re.search(HOOK_READ_KEYS, f"team/{key}")
    assert not re.search(HOOK_READ_KEYS, f"{key}/notes")
