"""Operations over the wire models in `server.knowledge.api.models_vector_search`."""

from __future__ import annotations

from server.knowledge.api.models_vector_search import (
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app.vector_search_option import (
    handle_vector_search_set,
    handle_vector_search_status,
)
from server.operations.base import Operation, Role

vector_search_status = Operation(
    name="knowledge.vector_search_status",
    maturity="experimental",
    input_model=VectorSearchStatusInput,
    output_model=VectorSearchStatusOutput,
    handler=handle_vector_search_status,
    idempotent=True,
    required_role=Role.VIEWER,
)
vector_search_set = Operation(
    name="knowledge.vector_search_set",
    maturity="experimental",
    input_model=VectorSearchSetInput,
    output_model=VectorSearchSetOutput,
    handler=handle_vector_search_set,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

OPERATIONS: list[Operation] = [vector_search_status, vector_search_set]
