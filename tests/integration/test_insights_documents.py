"""insights.query counts documents by tag, source link and date, and reads no text.

The analyst user holds column grants on `tags`, `source_link` and `dated_at` of
`loom.documents` (`server/insights/domain/analysis.py`). The row policy holds a count
to the request's org and namespace, and a statement that names a text column is
refused by ClickHouse's grants.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

_BY_TAG_AND_MONTH = (
    "SELECT tag, toStartOfMonth(dated_at) AS month, count() AS n "
    "FROM loom.documents ARRAY JOIN tags AS tag "
    "WHERE source_link != '' GROUP BY tag, month ORDER BY tag, month"
)


def _call(base: str, token: str, op: str, body: dict) -> httpx.Response:
    """One call, waiting out a rate limit: both ops have a small bucket."""
    for _ in range(10):
        r = httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
        if r.status_code != 429:
            return r
        time.sleep(float(r.headers.get("Retry-After") or 1))
    return r


def _add(base: str, token: str, org: str, namespace: str, name: str, **fields: object) -> None:
    body = {
        "org": org,
        "namespace": namespace,
        "source_uri": f"docs://{name}",
        "title": name,
        "content": f"The text of {name}.",
        **fields,
    }
    r = _call(base, token, "knowledge.add", body)
    assert r.status_code == 200, r.text


def _rows(base: str, token: str, org: str, namespace: str, sql: str) -> list[list]:
    r = _call(base, token, "insights.query", {"org": org, "namespace": namespace, "sql": sql})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


@pytest.mark.lite_differs(
    "insights.query answers 503 ANALYSIS_UNAVAILABLE: SQL access runs as the analyst user, "
    "which chDB does not have"
)
def test_count_by_tag_and_month_reads_only_the_callers_namespaces(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a count takes in a document of another namespace or another org, when a
    # grant on one of the three columns is missing, or when an undated document reads
    # another date than its write time.
    nonce = uuid.uuid4().hex[:12]
    org, other_org = unique_org("insights-docs"), unique_org("insights-docs-other")
    ns, other_ns = f"docs-{nonce}", f"other-{nonce}"
    writer = mint_test_token(org=org, namespaces=[ns, other_ns])
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    other_writer = mint_test_token(org=other_org, namespaces=[ns])
    march = {"source_modified_at": "2024-03-12T09:00:00+00:00"}
    link = "https://docs.example.com/"
    # Same tag and same month as the caller's rows: a count that leaks one is one too high.
    foreign = {"tags": ["team:search"], "source_link": f"{link}foreign", **march}
    _add(control_plane_url, writer, org, other_ns, "other-namespace", **foreign)
    # The other org uses the caller's namespace name: only the org tells them apart.
    _add(control_plane_url, other_writer, other_org, ns, "other-org", **foreign)
    for name, tags, modified_at in (
        ("guide-a", ["team:search", "kind:guide"], "2024-03-10T12:00:00+00:00"),
        ("note-b", ["team:search"], "2024-03-20T12:00:00+00:00"),
        ("guide-c", ["team:search", "kind:guide"], "2024-04-15T12:00:00+00:00"),
    ):
        _add(
            control_plane_url,
            writer,
            org,
            ns,
            name,
            tags=tags,
            source_link=f"{link}{name}",
            source_modified_at=modified_at,
        )
    _add(control_plane_url, writer, org, ns, "undated", tags=["team:search"])

    one_foreign_row = [["team:search", "2024-03-01", 1]]
    for token, scope_org, scope_ns in ((writer, org, other_ns), (other_writer, other_org, ns)):
        # ClickHouse's copy can trail the write; each foreign row is there before the count.
        wait_until(
            lambda t=token, o=scope_org, n=scope_ns: (
                _rows(control_plane_url, t, o, n, _BY_TAG_AND_MONTH) == one_foreign_row
            ),
            max_wait=30,
            description=f"the document of {scope_org}/{scope_ns} to reach ClickHouse",
        )
    expected = [
        ["kind:guide", "2024-03-01", 1],
        ["kind:guide", "2024-04-01", 1],
        ["team:search", "2024-03-01", 2],
        ["team:search", "2024-04-01", 1],
    ]
    wait_until(
        lambda: (
            _rows(control_plane_url, viewer, org, ns, "SELECT count() FROM loom.documents") == [[4]]
        ),
        max_wait=30,
        description="the caller's four documents to reach ClickHouse",
    )
    assert _rows(control_plane_url, viewer, org, ns, _BY_TAG_AND_MONTH) == expected
    by_link = _rows(
        control_plane_url,
        viewer,
        org,
        ns,
        "SELECT source_link, toString(toDate(dated_at)) FROM loom.documents "
        "WHERE source_link != '' ORDER BY source_link",
    )
    assert by_link == [
        [f"{link}guide-a", "2024-03-10"],
        [f"{link}guide-c", "2024-04-15"],
        [f"{link}note-b", "2024-03-20"],
    ]
    # No source date and no link: the date is the write time and the link is empty.
    undated = _rows(
        control_plane_url,
        viewer,
        org,
        ns,
        "SELECT source_link, dated_at = ingested_at, tags FROM loom.documents "
        "WHERE source_uri = 'docs://undated'",
    )
    assert undated == [["", 1, ["team:search"]]]


@pytest.mark.lite_differs(
    "insights.query answers 503 ANALYSIS_UNAVAILABLE: SQL access runs as the analyst user, "
    "which chDB does not have"
)
def test_a_statement_naming_metadata_is_refused_by_clickhouse(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when the analyst user holds a grant on a text column of loom.documents.
    nonce = uuid.uuid4().hex[:12]
    org, ns = unique_org("insights-docs-text"), f"docs-{nonce}"
    writer = mint_test_token(org=org, namespaces=[ns])
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    link = "https://docs.example.com/guide"
    _add(
        control_plane_url,
        writer,
        org,
        ns,
        "guide",
        content=f"text-{nonce}",
        description=f"description-{nonce}",
        metadata={"marker": f"metadata-{nonce}"},
        tags=["kind:guide"],
        source_link=link,
    )
    # The row is there and a granted column reads it, so a refusal below is the grant's.
    granted = "SELECT source_link, tags FROM loom.documents"
    wait_until(
        lambda: _rows(control_plane_url, viewer, org, ns, granted) == [[link, ["kind:guide"]]],
        max_wait=30,
        description="the document to reach ClickHouse",
    )
    for column in ("metadata", "content_preview", "content", "description"):
        r = _call(
            control_plane_url,
            viewer,
            "insights.query",
            {"org": org, "namespace": ns, "sql": f"SELECT {column} FROM loom.documents"},
        )
        assert r.status_code == 422, f"{column}: {r.status_code} {r.text[:300]}"
        # ClickHouse's access check answered, not a parse of the statement.
        assert "ACCESS_DENIED" in r.text or "Not enough privileges" in r.text, r.text[:300]
        assert nonce not in r.text, column
