"""code.draft_targets in process against ClickHouse: a nested file offers its directory
and the module above it with their live file counts; a waiting draft shows on load; a
reader may not draft and is told no draft state; a repository the caller cannot read
answers as an unknown one. Skips without LOOM_CH_HOST (house rule)."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import AuthInsufficientError, NotFoundError
from tests.integration.test_code_draft_doc import (
    MAINTAINER,
    ORG,
    _one,
    _Space,
    acting,
)
from tests.integration.test_code_draft_doc import space as space  # the fixture

pytestmark = pytest.mark.asyncio

READER = "reader@example.com"
NESTED = {
    "src/pkg/storage/s3.py": "def put(data):\n    return data\n",
    "src/pkg/storage/gcs.py": "def upload(data):\n    return data\n",
    "src/pkg/util.py": "def clamp(n):\n    return max(0, n)\n",
    "src/pkg/base.py": "class Store:\n    pass\n",
    "src/pkg/cli.py": "def main():\n    return 0\n",
    "src/pkg/README.md": "# pkg\n\nStores uploads.\n",
}


async def _targets(repo: str, path: str = "src/pkg/storage/s3.py") -> Any:
    from server.code.api.models_draft_doc import CodeDraftTargetsInput
    from server.code.app.draft_targets import handle_code_draft_targets

    return await handle_code_draft_targets(CodeDraftTargetsInput(org=ORG, repo=repo, path=path))


async def test_nested_file_offers_directory_and_module(space: _Space) -> None:
    r = await space.repo(NESTED)
    with acting(MAINTAINER, r.trunk):
        answer = await _targets(r.name)
    assert (answer.repo, answer.namespace, answer.may_draft, answer.degraded) == (
        r.name,
        r.trunk,
        True,
        [],
    )
    assert [(t.path, t.kind, t.files, t.source_uri, t.state) for t in answer.targets] == [
        ("src/pkg/storage", "directory", 2, "code-doc:src/pkg/storage", "none"),
        ("src/pkg", "module", 6, "code-doc:src/pkg", "none"),
    ]
    assert answer.targets[0].command == f"loom docs from-code src/pkg/storage --repo {r.name}"


async def test_waiting_draft_shows_on_load(space: _Space) -> None:
    r = await space.repo(NESTED)
    with acting(MAINTAINER, r.trunk):
        row = await _one(r, "src/pkg/storage")
        directory, module = (await _targets(r.trunk)).targets
    assert row.outcome == "draft"
    assert (directory.state, directory.draft_id, directory.review_url) == (
        "waiting",
        row.draft_id,
        row.review_url,
    )
    assert (module.state, module.draft_id) == ("none", "")


async def test_reader_may_not_draft(space: _Space) -> None:
    from server.code.api.models_draft_doc import CodeDraftDocInput
    from server.code.app.draft_doc import handle_code_draft_doc

    r = await space.repo(NESTED)
    with acting(MAINTAINER, r.trunk):
        await _one(r, "src/pkg/storage")
    with acting(READER, r.trunk, role="viewer"):
        answer = await _targets(r.name)
        with pytest.raises(AuthInsufficientError) as refused:
            await handle_code_draft_doc(CodeDraftDocInput(org=ORG, repo=r.name, path="src/pkg"))
    assert answer.may_draft is False
    assert [(t.state, t.draft_id) for t in answer.targets] == [("unknown", ""), ("unknown", "")]
    assert refused.value.message.startswith(f"You can't add documents to {r.name}")


async def test_unreadable_repository_is_404(space: _Space) -> None:
    r = await space.repo(NESTED)
    with acting(READER, "team-elsewhere", role="viewer"):
        with pytest.raises(NotFoundError) as unreadable:
            await _targets(r.name)
        with pytest.raises(NotFoundError) as unknown:
            await _targets("acme/no-such-repo")
    assert unreadable.value.message == f"No repository {r.name} here, or you can't read it."
    assert unknown.value.message == "No repository acme/no-such-repo here, or you can't read it."
    assert unreadable.value.extra == unknown.value.extra
