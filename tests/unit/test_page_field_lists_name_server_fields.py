"""A page's field list names only fields the
server's row model has — an unknown name is a 422 and a broken page (a key
of a TypeScript interface the server row does not have, say). Every page constant is checked here against its model."""

from __future__ import annotations

import json
import re
from pathlib import Path

from server.code.api import models_repos as code
from server.insights.api import models_audit
from server.knowledge.api import models_conversations as conversations
from server.knowledge.api import models_knowledge as knowledge
from server.memory.api import models_crud as memory_crud
from server.tasks.api import models_run as run

_ROOT = Path(__file__).resolve().parents[2]


def _const(path: str, name: str) -> set[str]:
    src = (_ROOT / path).read_text()
    i = src.index(f"{name} = [")
    body = src[i + len(f"{name} = [") : src.index("];", i)]
    body = re.sub(r"//[^\n]*", "", body)
    return set(json.loads("[" + body.strip().rstrip(",") + "]"))


def test_every_page_field_list_is_a_subset_of_its_row_model() -> None:
    checks = [
        ("frontend/src/api.ts", "CODE_REPOS_FIELDS", code.CodeRepoSummary),
        ("frontend/src/views/admin/Audit.tsx", "ACTIVITY_FIELDS", models_audit.AuditListRow),
        ("frontend/src/views/Runs.tsx", "RUNS_FIELDS", run.RunRow),
        (
            "frontend/src/views/Conversations.tsx",
            "THREADS_FIELDS",
            conversations.ConversationThreadSummary,
        ),
        ("frontend/src/views/Documents.tsx", "LIBRARY_LIST_FIELDS", knowledge._KnowledgeListEntry),
        ("frontend/src/views/RepoDocumentsPanel.tsx", "FIELDS", knowledge._KnowledgeListEntry),
        (
            "frontend/src/views/memoryListReads.ts",
            "MEMORIES_LIST_FIELDS",
            memory_crud._MemoryListEntry,
        ),
    ]
    for path, name, model in checks:
        fields = _const(path, name)
        known = set(model.model_fields)
        assert fields <= known, (
            f"{name} names fields {sorted(fields - known)} that {model.__name__} does not have"
        )
        assert fields, name


def test_the_dashboard_test_doubles_keep_what_code_repos_always_sends() -> None:
    """The two stand-ins for `code.repos` project a row as the server does. One that keeps
    a key the server drops lets a page pass its tests on a field its own read never
    brings."""
    from server.code.app.repos import CODE_REPOS_ALWAYS

    for path in ("frontend/src/test/codeRepos.ts", "frontend/e2e/fixtures.ts"):
        assert _const(path, "CODE_REPOS_ALWAYS") == set(CODE_REPOS_ALWAYS), path
    # The page names none of them but `namespace`: a replica of the build before a field
    # refuses a list that names it.
    named = _const("frontend/src/api.ts", "CODE_REPOS_FIELDS") & set(CODE_REPOS_ALWAYS)
    assert named == {"namespace"}
