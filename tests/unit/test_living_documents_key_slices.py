"""The living-document reads and deletes that bind a caller's key list cut it to what one
form field carries (`ch_params.FIELD_BYTES`): a reconcile page, a probe, a retry cursor's
documents, a range's commits or globs, a user's keys and a pass's repositories are wider
than ClickHouse's 128 KiB field limit once the addresses are long `repo-doc:` URIs, and a
statement that binds them whole fails with "Field value too long".

A defect these fail on: a statement that binds such a list in one parameter, a key bound
twice or dropped, and an answer that keeps only one slice's rows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.store.index import CodeRepo
from server.core.ch_params import FIELD_BYTES
from server.erasure.store import steps_living_documents as living_steps
from server.knowledge.store import document_anchors, document_marks, document_parses, documents
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
TRUNK = "code-acme-handbook-0123456789ab"
# 2,000 documents of a repository, 236 KB as one parameter
DOCS = [
    (TRUNK, f"repo-doc:github.com/acme/handbook:docs/runbooks/section-{i:05d}-of-the-guide.md")
    for i in range(2_000)
]


def _echo(param: str, **fields: Any) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """A row per document the statement bound in `param`."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"namespace": k[0], "source_uri": k[1], **fields} for k in params[param]]

    return answer


def _slices(ch: RecordingCH, param: str) -> list[list[Any]]:
    """Every value bound as `param`, each within one form field; more than one."""
    bound = [list(s.params[param]) for s in ch.calls if param in s.params]
    assert len(bound) > 1
    assert all(len(format_bind_value(b).encode()) <= FIELD_BYTES for b in bound)
    return bound


Read = Callable[[RecordingCH], Awaitable[Any]]
READS: list[tuple[str, Read, str, dict[str, Any]]] = [
    (
        "currency",
        lambda ch: document_parses.currency(ORG, DOCS, ch=ch),
        "keys",
        {"tombstoned_at": None, "names_decisions": 0},
    ),
    (
        "sections",
        lambda ch: document_parses.sections_of_many(ORG, DOCS, ch=ch),
        "keys",
        {"sections": []},
    ),
    ("reconcile rows", lambda ch: documents.reconcile_rows(ORG, DOCS, ch=ch), "keys", {}),
    (
        "anchors",
        lambda ch: document_anchors.for_documents_many(ORG, DOCS, code_namespaces=[TRUNK], ch=ch),
        "docs",
        {},
    ),
]


@pytest.mark.parametrize(
    ("read", "param", "fields"), [r[1:] for r in READS], ids=[r[0] for r in READS]
)
async def test_a_page_of_long_addresses_is_read_a_slice_at_a_time(
    read: Read, param: str, fields: dict[str, Any]
) -> None:
    ch = RecordingCH().on("FROM loom.", _echo(param, **fields))
    answered = await read(ch)
    assert [k for part in _slices(ch, param) for k in part] == sorted(DOCS)
    assert len(answered) == len(DOCS)


async def test_open_marks_and_their_versions_are_read_a_slice_at_a_time() -> None:
    keys = [(ns, uri, "s1", "code") for ns, uri in DOCS]
    ch = (
        RecordingCH()
        .on("FROM loom.document_open_marks FINAL", [])
        .on(
            "max(version)",
            lambda sql, params: [
                {"namespace": n, "source_uri": u, "section_key": s, "cause": c, "version": 7}
                for n, u, s, c in params["keys"]
            ],
        )
    )
    assert await document_marks.open_of_documents(ORG, DOCS, ch=ch) == {}
    versions = await document_marks.open_key_versions(ORG, keys, ch=ch)
    assert [k for part in _slices(ch, "docs") for k in part] == sorted(DOCS)
    assert [k for part in _slices(ch, "keys") for k in part] == sorted(keys)
    assert versions == dict.fromkeys(keys, 7)


async def test_a_long_range_reads_its_commits_and_glob_buckets_a_slice_at_a_time() -> None:
    commits = [f"{i:040x}" for i in range(3_000)]
    buckets = [(f"docs/runbooks/area-{i:05d}/", f"#ext:.md-{i}") for i in range(3_000)]
    ch = RecordingCH().on("FROM loom.document_anchors FINAL", [])
    assert await document_anchors.follow_rows_for_commits(ORG, TRUNK, commits, ch=ch) == []
    assert await document_anchors.glob_rows(ORG, TRUNK, buckets, ch=ch) == []
    assert [c for part in _slices(ch, "values") for c in part] == sorted(commits)
    assert [b for part in _slices(ch, "buckets") for b in part] == sorted(buckets)


async def test_a_users_keys_are_read_and_deleted_a_slice_at_a_time() -> None:
    keys = [(ns, uri, "s1", "code") for ns, uri in DOCS]
    ch = RecordingCH().on("SELECT DISTINCT", []).on("count()", [{"n": 0}])
    assert await living_steps._episodes_of(ch, keys, "", {"org": ORG}) == []  # type: ignore[arg-type]
    assert [k for part in _slices(ch, "keys") for k in part] == sorted(keys)
    ch.calls.clear()
    assert await living_steps._delete_all(ch, living_steps.OPEN_MARKS, keys, "", {"org": ORG}) == 0  # type: ignore[arg-type]
    assert [k for part in _slices(ch, "keys") for k in part] == keys


async def test_a_pass_detail_for_many_repositories_writes_past_every_slices_newest() -> None:
    pairs: Sequence[tuple[str, str]] = [
        (f"org-{i:05d}-of-a-large-deployment", f"code-org-{i:05d}-repository-trunk")
        for i in range(2_000)
    ]
    newest = iter(range(100, 200))
    ch = RecordingCH().on("max(version)", lambda sql, params: [{"v": next(newest)}])
    await CodeRepo(ch).write_key_rows("doc_anchors_pass", {p: ("ok", "{}") for p in pairs})  # type: ignore[arg-type]
    slices = _slices(ch, "pairs")
    assert [p for part in slices for p in part] == sorted(pairs)
    rows = ch.inserted("code_index_state")
    assert len(rows) == len(pairs)
    assert {r["version"] for r in rows} == {100 + len(slices) - 1}
