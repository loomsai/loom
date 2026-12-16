"""The `loom_code_doc` object a document drafted from code carries in its metadata: what
it was drafted from, so a redraft can tell whether anything changed and whether people
edited the text since. Publishing copies a draft's metadata to the document. Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain import draft_doc

META_KEY = "loom_code_doc"
PURPOSE_LINE_CHARS_MAX = 200  # not a setting: the index page's line for a module

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX12 = re.compile(r"[0-9a-f]{12}")


@dataclass(frozen=True, slots=True)
class CodeDocMeta:
    digest: str  # 64 hex: the digest of everything the text was drafted from
    commit: str  # 12 hex: the indexed head the draft was built at
    drafted_sha256: str  # 64 hex: sha256_document_text(f"{title}\n{content}") as drafted
    paths: tuple[str, ...]  # the scope it covers; "/" for the repository root
    tree_root: str  # "" for a call on one path; the tree call's scope otherwise
    purpose: str  # the first purpose sentence without its citation; "" for none


def meta_of(metadata: object) -> CodeDocMeta | None:
    """The `loom_code_doc` object of a draft's or a document's metadata; None when absent
    or malformed (a field of the wrong type, `digest` or `drafted_sha256` not 64 lower
    hex, `commit` not 12 lower hex, `paths` empty). A malformed object reads as absent: a
    person's edit that kept a broken copy is then treated as text people wrote."""
    raw = metadata.get(META_KEY) if isinstance(metadata, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    digest, commit, sha, paths = (
        raw.get(k) for k in ("digest", "commit", "drafted_sha256", "paths")
    )
    if not (
        isinstance(digest, str)
        and _HEX64.fullmatch(digest)
        and isinstance(commit, str)
        and _HEX12.fullmatch(commit)
        and isinstance(sha, str)
        and _HEX64.fullmatch(sha)
        and isinstance(paths, list)
        and paths
        and all(isinstance(p, str) for p in paths)
    ):
        return None

    def text(key: str) -> str:
        value = raw.get(key)
        return value if isinstance(value, str) else ""

    return CodeDocMeta(
        digest=digest,
        commit=commit,
        drafted_sha256=sha,
        paths=tuple(paths),
        tree_root=text("tree_root"),
        purpose=text("purpose")[:PURPOSE_LINE_CHARS_MAX],
    )


def meta_json(m: CodeDocMeta) -> dict[str, Any]:
    """`{META_KEY: {...}}` with `paths` as a list, for a write's `metadata`."""
    return {
        META_KEY: {
            "digest": m.digest,
            "commit": m.commit,
            "drafted_sha256": m.drafted_sha256,
            "paths": list(m.paths),
            "tree_root": m.tree_root,
            "purpose": m.purpose,
        }
    }


def redraft_command(
    *,
    source_uri: str,
    namespace: str,
    tags: Sequence[str],
    metadata: Mapping[str, Any],
    content_sha256: str,
    repo_names: Mapping[str, str],
) -> str:
    """The command that drafts a code document again while its live text is the text
    code.draft_doc drafted: tagged `draft_doc.DOC_TAG` and `repo:<id>` of a
    repository `repo_names` names (id -> trunk code namespace, the name --repo takes),
    with a well-formed `loom_code_doc` whose `drafted_sha256` is `content_sha256`.
    `--namespace` when the document is outside the trunk; `--tree` for an index page. ''
    otherwise, and when the caller sent no namespace or hash.

    The repository comes from the registry by the tag, never from metadata, and the path
    is shell-quoted: a forged `loom_code_doc` with a matching hash yields at most a quoted
    command for a path of the repository the document is already tagged with."""
    if not namespace or not content_sha256 or draft_doc.DOC_TAG not in tags:
        return ""
    meta = meta_of(metadata)
    if meta is None or meta.drafted_sha256 != content_sha256:
        return ""
    rid = next((t.removeprefix("repo:") for t in tags if t.startswith("repo:")), "")
    trunk = repo_names.get(rid, "")
    if not trunk:
        return ""
    key = meta.paths[0]
    return draft_doc.from_code_command(
        "" if key == "/" else key,
        repo=trunk,
        namespace=None if namespace == trunk else namespace,
        flag="--tree" if source_uri.startswith(draft_doc.INDEX_PREFIX) else "",
    )
