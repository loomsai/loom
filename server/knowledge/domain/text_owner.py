"""Where a document's text is changed: in Loom, in a repository's file Loom mirrors, at
the source a sync copies, or by uploading a new revision of an ingested file.

Every note that tells an agent how to fix a section, and the refusal of a text write to
a mirrored document, read it from here. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel

from server.code.domain.index.repo_documents import repo_document_of
from server.core.content_tag import CONTENT
from server.knowledge.domain.code_doc_meta import redraft_command
from server.knowledge.domain.mcp_identity import resource_address
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

TextOwnerKind = Literal["loom", "repository", "source", "file"]


class TextOwner(BaseModel):
    """Where the document's text is changed."""

    # `loom` (written as text: change it with knowledge.upsert), `repository` (a
    # repository's Markdown file Loom mirrors: edit the file and commit), `source`
    # (synced: fix it at its source; an edit here lasts until the next sync) or `file`
    # (an ingested upload: upload a new revision).
    kind: TextOwnerKind
    # repository: the repository's id (as its `repo:<id>` tag names it), its display name
    # (its trunk code namespace, the name --repo takes), the file's path from the
    # repository root, and the file's link at the code host ('' none).
    repo: str = ""
    repo_name: str = ""
    repo_path: Annotated[str, CONTENT] = ""
    link: str = ""
    # source: the source's name and the document's link at the source ('' none).
    source_name: str = ""
    source_link: str = ""
    # loom: the command that drafts the document again from the code index while its live
    # text is the text Loom drafted; a mark note's fix names it. '' otherwise.
    redraft: str = ""


LOOM_OWNER = TextOwner(kind="loom")


def _text(metadata: Mapping[str, Any], key: str) -> str:
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


def owned_outside_loom(source_uri: str, tags: Sequence[str], actor: str) -> bool:
    """Whether the text of a document is changed outside Loom and copied in, by the first
    two rules of `text_owner`: a repository's own document, or a source's copy."""
    return (
        repo_document_of(source_uri, tags) is not None
        or actor == SYNC_WORKER_ACTOR
        or resource_address(source_uri) is not None
    )


def text_owner(
    *,
    source_uri: str,
    tags: Sequence[str],
    metadata: Mapping[str, Any],
    actor: str,
    fmt: str,
    ingestion_id: str,
    source_link: str,
    repo_names: Mapping[str, str],
    synced_name: str = "",
    namespace: str = "",
    content_sha256: str = "",
) -> TextOwner:
    """Where the text of the document at `source_uri` is changed, by the first rule that
    holds: a repository's own document (`repo-doc:<id>:<path>` tagged as one; `repo_names`
    maps an id to its display name); a source's copy (`synced_name` names the source, the
    sync wrote it, or the address is an MCP worker copy's); an ingested file (`fmt` or
    `ingestion_id` set); else Loom. A synced file also has a format, so the source rule
    comes first. `source_link` is the served link, never the raw metadata value.

    `namespace` and `content_sha256` are the document's: a caller that sends them gets, for
    a document drafted from code whose live text is the drafted text, its redraft command
    in `redraft` (`code_doc_meta.redraft_command`)."""
    found = repo_document_of(source_uri, tags)
    if found is not None:
        rid, path = found
        return TextOwner(
            kind="repository",
            repo=rid,
            repo_name=repo_names.get(rid, rid),
            repo_path=_text(metadata, "repo_path") or path,
            link=source_link,
        )
    resource = resource_address(source_uri)
    if synced_name or actor == SYNC_WORKER_ACTOR or resource is not None:
        name = synced_name or _text(metadata, "source_name") or (resource[0] if resource else "")
        return TextOwner(kind="source", source_name=name, source_link=source_link)
    if fmt or ingestion_id:
        return TextOwner(kind="file")
    command = redraft_command(
        source_uri=source_uri,
        namespace=namespace,
        tags=tags,
        metadata=metadata,
        content_sha256=content_sha256,
        repo_names=repo_names,
    )
    return TextOwner(kind="loom", redraft=command) if command else LOOM_OWNER
