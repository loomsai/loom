"""Decision links: marks every document resting on a decision that changed since the
document was written or confirmed, within a minute of the change; a namespace whose
memory and record writes, edges and lapses have not moved costs no statement
(`server.knowledge.app.decision_link_pass`; docs/architecture/living-documents.md)."""

from __future__ import annotations

from typing import Any

WORKER = "doc_decision_links"


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import decision_link_pass

    return await decision_link_pass.run(WORKER)
