"""Sentences that every operation of one kind carries in a field's description."""

from __future__ import annotations

import typing
from typing import Any

from server.knowledge.domain.mcp_worker_source import NO_DECLARATION
from server.operations.registry import ALL_OPERATIONS


def _literals(annotation: Any) -> set[str]:
    """Every string a `Literal` inside `annotation` admits."""
    annotation = getattr(annotation, "__value__", annotation)
    if typing.get_origin(annotation) is typing.Literal:
        return {value for value in typing.get_args(annotation) if isinstance(value, str)}
    return {value for inner in typing.get_args(annotation) for value in _literals(inner)}


def test_worker_and_live_status_name_the_declaration() -> None:
    """Fails when a `knowledge.source.*` operation whose `status` admits `denied` does
    not say that `denied` is also what a client without a declaration is answered: the
    output schema (the OpenAPI document and the MCP `full` profile) is where a caller
    reads what `denied` means."""
    assert NO_DECLARATION == (
        " `denied` is also the answer to a client that sent no session protection declaration."
    )
    described: dict[str, str] = {}
    for op in ALL_OPERATIONS:
        status = op.output_model.model_fields.get("status")
        if not op.name.startswith("knowledge.source.") or status is None:
            continue
        if "denied" in _literals(status.annotation):
            described[op.name] = status.description or ""
    # The walk reaches the live read and the setup operations, so it cannot pass empty.
    assert {"knowledge.source.live", "knowledge.source.worker_accounts"} <= set(described)
    assert sorted(op for op, text in described.items() if not text.endswith(NO_DECLARATION)) == []
