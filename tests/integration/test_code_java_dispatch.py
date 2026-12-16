"""`code.callers` on a Java override, from rows the ingest stored: the `inherits` edge the
Java heritage pass writes takes the walk from `Impl.run` to `Base.run`, whose same-file
caller is listed, while a call through a variable typed as the base in another file stays
a candidate site. On the Java class, the walk folds its methods through `members_of`'s
`.` member arm on a real ClickHouse."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("tree_sitter_java")

from server.code.api.models_symbol import CodeCallersInput
from server.code.app.index.ingest import ingest_file
from server.code.app.symbol.graph import handle_code_callers
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._resources import unique_org

# Dotted, SCRIPT scopes: a `.java` file at the repository root is NATIVE and binds nothing
# repository-wide
_DIR = "src/main/java/com/acme"
_SCOPE = "src.main.java.com.acme"
_BASE = b"""package com.acme;

class Base {
    void run() {}

    static void go(Base b) {
        b.run();
    }
}
"""
_IMPL = b"""package com.acme;

class Impl extends Base {
    @Override
    void run() {}
}
"""
# Java calls have no receiver types, and the repository holds two `run` methods: the
# stamped resolver declines this site
_CALLER = b"""package com.acme;

class Caller {
    void call(Base b) {
        b.run();
    }
}
"""
_COMMIT = "b" * 40


async def _ingest(repo: CodeRepo, org: str, ns: str, path: str, source: bytes) -> None:
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    await ingest_file(
        repo,
        org,
        ns,
        path=path,
        source=source,
        commit_sha=_COMMIT,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )


@pytest.mark.asyncio
async def test_callers_of_a_java_override_follow_its_base(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("java-dispatch"), "acme"
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    await get_client().connect()
    repo = CodeRepo()
    for name, source in (("Base", _BASE), ("Impl", _IMPL), ("Caller", _CALLER)):
        await _ingest(repo, org, ns, f"{_DIR}/{name}.java", source)

    # an agent writes a Java member as `Type.member`
    out = await handle_code_callers(CodeCallersInput(org=org, namespace=ns, name="Impl.run"))
    assert out.seed_symbols == [f"{_SCOPE}.Impl::Impl.run"]
    assert out.dispatch_seeds == [{"symbol": f"{_SCOPE}.Base::Base.run", "via": "inherits"}]
    assert [(e.from_symbol, e.path, e.line, e.confidence) for e in out.edges] == [
        (f"{_SCOPE}.Base::Base.go", f"{_DIR}/Base.java", 7, 1.0)
    ]
    assert "dispatch_seeds_missing" not in out.causes

    wide = await handle_code_callers(
        CodeCallersInput(org=org, namespace=ns, name="Impl.run", include_ambiguous=True)
    )
    assert f"{_SCOPE}.Caller::Caller.call" not in {e.from_symbol for e in wide.edges}
    assert wide.candidate_sites is not None
    sites = [(s.path, s.line) for g in wide.candidate_sites.groups for s in g.sites]
    assert (f"{_DIR}/Caller.java", 5) in sites

    cls = await handle_code_callers(CodeCallersInput(org=org, namespace=ns, name="Impl"))
    assert cls.seed_symbols == [f"{_SCOPE}.Impl::Impl"]
    assert "callers of 1 member(s) are included" in cls.note
    members = await repo.members_of(org, ns, [f"{_SCOPE}.Impl::Impl", f"{_SCOPE}.Base::Base"])
    assert sorted(r["qualified_name"] for r in members) == [
        f"{_SCOPE}.Base::Base.go",
        f"{_SCOPE}.Base::Base.run",
        f"{_SCOPE}.Impl::Impl.run",
    ]
