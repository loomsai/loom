"""knowledge.search, knowledge.get and knowledge.list as the ops serve them: with a read
receipt.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handlers are wrapped here
and the ops are declared with these. A handler another op calls directly records nothing
of its own: that op's receipt covers what its answer carries.
"""

from __future__ import annotations

from server.knowledge.app.document_reads import handle_knowledge_get, handle_knowledge_list
from server.knowledge.app.knowledge_search import handle_knowledge_search
from server.memory.app.read_receipts import (
    knowledge_get_items,
    knowledge_items,
    knowledge_list_items,
    records_receipts,
)

receipted_knowledge_search = records_receipts(knowledge_items)(handle_knowledge_search)
# A get notes the namespace's own document it serves, and names a source's copy.
receipted_knowledge_get = records_receipts(knowledge_get_items)(handle_knowledge_get)
receipted_knowledge_list = records_receipts(knowledge_list_items)(handle_knowledge_list)
