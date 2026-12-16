"""Where a document's text is changed (`text_owner`): the first rule that holds decides."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index import repo_documents
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.domain.text_owner import LOOM_OWNER, TextOwner, text_owner

_RID = "a1b2c3d4e5"
_SOURCE_ID = "6f1c2b9e-4a7d-4c3b-9b1e-2f8a6d5c4b3a"
_RESOURCE = "mcp-resource:" + "ab" * 32 + "#" + _SOURCE_ID


def _owner(**over: Any) -> TextOwner:
    args: dict[str, Any] = {
        "source_uri": "docs/guide.md",
        "tags": [],
        "metadata": {},
        "actor": "human:dana",
        "fmt": "",
        "ingestion_id": "",
        "source_link": "",
        "repo_names": {},
    }
    return text_owner(**(args | over))


def test_a_repository_document_names_its_repository_by_display_name_and_path() -> None:
    owner = _owner(
        source_uri=repo_documents.address(_RID, "docs/auth.md"),
        tags=[repo_documents.KIND_TAG, f"repo:{_RID}"],
        source_link="https://example.com/widgets/blob/main/docs/auth.md",
        repo_names={_RID: "widgets"},
    )
    assert owner == TextOwner(
        kind="repository",
        repo=_RID,
        repo_name="widgets",
        repo_path="docs/auth.md",
        link="https://example.com/widgets/blob/main/docs/auth.md",
    )


def test_a_repository_document_without_a_display_name_is_named_by_its_id() -> None:
    owner = _owner(
        source_uri=repo_documents.address(_RID, "README.md"),
        tags=[repo_documents.KIND_TAG],
        metadata={"repo_path": "README.md"},
    )
    assert (owner.kind, owner.repo_name, owner.repo_path) == ("repository", _RID, "README.md")


def test_a_repo_doc_address_without_the_kind_tag_is_loom_text() -> None:
    assert _owner(source_uri=repo_documents.address(_RID, "docs/a.md")) == LOOM_OWNER


@pytest.mark.parametrize(
    ("over", "name"),
    [
        ({"synced_name": "wiki"}, "wiki"),
        ({"actor": SYNC_WORKER_ACTOR, "metadata": {"source_name": "drive"}}, "drive"),
        ({"source_uri": _RESOURCE}, _SOURCE_ID),
    ],
    ids=["synced_from", "sync_actor", "mcp_resource_address"],
)
def test_a_source_copy_is_fixed_at_its_source(over: dict[str, Any], name: str) -> None:
    owner = _owner(source_link="https://wiki.example.com/p/1", **over)
    assert owner == TextOwner(
        kind="source", source_name=name, source_link="https://wiki.example.com/p/1"
    )


def test_a_synced_file_with_a_format_is_the_sources_not_an_upload() -> None:
    owner = _owner(synced_name="drive", fmt="docx", ingestion_id="ing-1")
    assert owner.kind == "source"


@pytest.mark.parametrize("over", [{"fmt": "pdf"}, {"ingestion_id": "ing-1"}])
def test_an_ingested_file_is_changed_by_a_new_upload(over: dict[str, Any]) -> None:
    assert _owner(**over) == TextOwner(kind="file")


def test_a_metadata_value_that_is_not_text_is_ignored() -> None:
    owner = _owner(actor=SYNC_WORKER_ACTOR, metadata={"source_name": ["not", "text"]})
    assert owner == TextOwner(kind="source", source_name="")
    repo = _owner(
        source_uri=repo_documents.address(_RID, "docs/a.md"),
        tags=[repo_documents.KIND_TAG],
        metadata={"repo_path": 7},
    )
    assert repo.repo_path == "docs/a.md"


def test_any_other_document_is_loom_text() -> None:
    assert _owner() == LOOM_OWNER


def test_a_tagged_writer_page_is_not_a_source_copy() -> None:
    """A page tagged `source:<name>` by a writer, not the sync, is that writer's text."""
    assert _owner(tags=["source:wiki"], metadata={"source_name": "wiki"}) == LOOM_OWNER


# ---- A document drafted from code names its redraft while its text is the drafted one

_SHA = "c" * 64
_TRUNK = "code-shop"


def _drafted(**over: Any) -> TextOwner:
    """The trunk's drafted, unedited document of src/pkg/storage."""
    meta = {"digest": "d" * 64, "commit": "4be1c2d0a9f3", "drafted_sha256": _SHA}
    args: dict[str, Any] = {
        "source_uri": "code-doc:src/pkg/storage",
        "tags": ["source-kind:code_doc", f"repo:{_RID}"],
        "metadata": {"loom_code_doc": meta | {"paths": ["src/pkg/storage"]}},
        "actor": "human:dana",
        "repo_names": {_RID: _TRUNK},
        "namespace": _TRUNK,
        "content_sha256": _SHA,
    }
    return _owner(**(args | over))


def test_a_drafted_code_document_names_its_redraft() -> None:
    owner = _drafted()
    assert (owner.kind, owner.redraft) == (
        "loom",
        "loom docs from-code src/pkg/storage --repo code-shop",
    )


def test_outside_the_trunk_names_the_namespace() -> None:
    owner = _drafted(
        source_uri="code-doc:github.com/acme/shop/src/pkg/storage", namespace="team-arch"
    )
    assert owner.redraft == (
        "loom docs from-code src/pkg/storage --repo code-shop --namespace team-arch"
    )


def test_index_page_adds_tree() -> None:
    from server.code.domain import draft_doc as dd

    uri = dd.index_address(scope=dd.Scope("src", is_dir=True), in_trunk=True, repo_ref="")
    meta = {"digest": "d" * 64, "commit": "4be1c2d0a9f3", "drafted_sha256": _SHA, "paths": ["src"]}
    owner = _drafted(source_uri=uri, metadata={"loom_code_doc": meta})
    assert owner.redraft == "loom docs from-code src --repo code-shop --tree"


def test_root_drafts_dot() -> None:
    meta = {"digest": "d" * 64, "commit": "4be1c2d0a9f3", "drafted_sha256": _SHA, "paths": ["/"]}
    owner = _drafted(source_uri="code-doc:/", metadata={"loom_code_doc": meta})
    assert owner.redraft == "loom docs from-code . --repo code-shop"


def test_a_path_is_quoted() -> None:
    meta = {
        "digest": "d" * 64,
        "commit": "4be1c2d0a9f3",
        "drafted_sha256": _SHA,
        "paths": ["docs and specs"],
    }
    owner = _drafted(metadata={"loom_code_doc": meta})
    assert owner.redraft == "loom docs from-code 'docs and specs' --repo code-shop"


@pytest.mark.parametrize(
    "over",
    [
        {"content_sha256": "e" * 64},  # people edited the text since it was drafted
        {"metadata": {"loom_code_doc": {"digest": "short", "drafted_sha256": _SHA}}},
        {"tags": [f"repo:{_RID}"]},  # not a document drafted from code
        {"repo_names": {}},  # its repository left the registry
        {"namespace": ""},  # a caller that sent no namespace
        {"content_sha256": ""},  # or no hash
    ],
    ids=["edited", "malformed", "untagged", "unregistered", "no-namespace", "no-hash"],
)
def test_no_redraft_when(over: dict[str, Any]) -> None:
    assert _drafted(**over) == LOOM_OWNER
