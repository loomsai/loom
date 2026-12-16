"""knowledge.search and knowledge.get as the ops serve them: with a read receipt.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the two handlers are wrapped
here and the ops are declared with these. A handler another op calls directly records
nothing of its own: that op's receipt covers what its answer carries.
"""

from __future__ import annotations

from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.app.knowledge_search import handle_knowledge_search
from server.memory.app.read_receipts import knowledge_items, records_receipts

receipted_knowledge_search = records_receipts(knowledge_items)(handle_knowledge_search)
# A get notes the one document it serves.
receipted_knowledge_get = records_receipts()(handle_knowledge_get)
