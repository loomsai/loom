"""A worker source's moved link and its documents' dates and authors, against a real
ClickHouse and a running server: a new revision that only carries a moved link rewrites
the copy's row and embeds nothing, a document id names one document per source, the
creation time and the author are stored apart from the source date, and a put from the
worker subject of another namespace's source writes nothing."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from tests.integration.test_source_worker_turn_ch import (
    HOME,
    WORKER,
    _assign_notes,
    _assigned,
    _chunk_rows,
    _claimed,
    _copy_row,
    _live_chunk_versions,
    _post,
    _upload,
)

OTHER_WORKER = "sa:fleet:tern"
OTHER_HOME = "fleet-tern"
_PUT = "knowledge.source.worker.put"
_TEXT = "# Mooring plan\n\nThe saltmarsh buoy is checked at every slack water by the pilot."
_A = "https://pages.example.com/a"
_B = "https://pages.example.com/b"


def _revision(link: str) -> str:
    """A listed revision that carries its link, as a version 2 mapping sends it."""
    return "r~" + hashlib.sha256(link.encode()).hexdigest()[:16]


def _live(ch_client: Any, org: str, namespace: str, uri: str) -> int:
    ((count,),) = ch_client.query(
        "SELECT count() FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return int(count)


def test_a_moved_link_rewrites_the_row_and_an_id_names_one_document_per_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a new revision that only moves the document's link writes or retires
    chunks, which an embedding would, leaves the old link or a second live document at
    the address; when the same id under another source lands at the same address; or when
    the worker subject of another namespace's source can put into this one."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "worker-moves")
    _assign_notes(base, mint_test_token, ch_client, org, OTHER_WORKER, OTHER_HOME)
    other = mint_test_token(
        org=org, namespaces=[OTHER_HOME], roles=["writer"], subject=OTHER_WORKER
    )
    mine = {"org": org, "namespace": HOME, "name": "notes"}
    mine["claim"] = _claimed(base, worker, org)["claim"]

    def put(token: str, scope: dict[str, Any], **fields: Any) -> dict[str, Any]:
        answer = _post(base, token, _PUT, {**scope, **_upload("d1", _TEXT, **fields)})
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    first = put(worker, mine, revision=_revision(_A), source_link=_A)
    uri = first["source_uri"]
    assert first["status"] == "stored"  # the sentinel: the copy is embedded and written
    before = _copy_row(ch_client, org, uri)
    chunk_rows = _chunk_rows(ch_client, org, uri)

    moved = put(worker, mine, revision=_revision(_B), source_link=_B)
    assert moved == {"status": "unchanged", "source_uri": uri}
    after = _copy_row(ch_client, org, uri)
    assert json.loads(after["metadata"])["source_link"] == _B
    assert json.loads(after["metadata"])["source_revision"] == _revision(_B)
    assert after["version"] > before["version"]
    assert _live(ch_client, org, HOME, uri) == 1
    assert _chunk_rows(ch_client, org, uri) == chunk_rows
    assert _live_chunk_versions(ch_client, org, uri) == [before["version"]]

    # The same id under the other namespace's source is that source's own document.
    theirs = {"org": org, "namespace": OTHER_HOME, "name": "notes"}
    theirs["claim"] = _claimed(base, other, org)["claim"]
    elsewhere = put(other, theirs, revision=_revision(_A), source_link=_A)
    assert elsewhere["status"] == "stored" and elsewhere["source_uri"] != uri
    assert _live(ch_client, org, OTHER_HOME, elsewhere["source_uri"]) == 1

    # That source's worker subject, writer of this namespace too, holds no claim here.
    reaching = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=OTHER_WORKER)
    for claim in (mine["claim"], theirs["claim"]):
        refused = _post(
            base,
            reaching,
            _PUT,
            {**mine, "claim": claim, **_upload("d2", "Not this source's page.")},
        )
        assert refused.status_code == 409, refused.text[:300]
        assert refused.json()["detail"]["code"] == "CLAIM_LOST"
    assert _copy_row(ch_client, org, uri)["version"] == after["version"]
    stored = _post(base, worker, "knowledge.source.worker.stored", mine)
    assert [item["document_id"] for item in stored.json()["items"]] == ["d1"]


def _metadata(document_id: str) -> dict[str, Any]:
    """The metadata a put of `document_id` with no link, dates or author stores."""
    return {
        "source_kind": "mcp",
        "source_reader": "pages",
        "source_name": "notes",
        "source_revision": "r1",
        "source_document_id": document_id,
        "source_link": "",
        "source_worker_subject": WORKER,
        "ingested_from": document_id,
        "ingested_format": "markdown",
    }


def test_a_creation_time_and_an_author_are_stored_apart_from_the_source_date(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a put's creation time or author is not stored under its own key, fills
    the source date, is stored when the put names neither, or when a creation time at
    the epoch is stored."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "worker-dates")
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    mine = {"org": org, "namespace": HOME, "name": "notes"}
    mine["claim"] = _claimed(base, worker, org)["claim"]

    def put(document_id: str, **fields: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """The stored metadata of the put, and the document as a member reads it."""
        answer = _post(base, worker, _PUT, {**mine, **_upload(document_id, _TEXT, **fields)})
        assert answer.status_code == 200 and answer.json()["status"] == "stored", answer.text
        uri = answer.json()["source_uri"]
        got = _post(
            base, member, "knowledge.get", {"org": org, "namespace": HOME, "source_uri": uri}
        )
        assert got.status_code == 200 and got.json()["found"], got.text[:300]
        return json.loads(_copy_row(ch_client, org, uri)["metadata"]), got.json()

    dated, read = put(
        "dated",
        modified_at="2026-03-02T09:30:00+00:00",
        created_at="2025-01-10T08:00:00+01:00",
        source_author="Ana Example",
    )
    assert dated == {
        **_metadata("dated"),
        "source_modified_at": "2026-03-02T09:30:00+00:00",
        "source_created_at": "2025-01-10T07:00:00+00:00",
        "source_author": "Ana Example",
    }
    assert read["source_modified_at"] == "2026-03-02T09:30:00+00:00"

    plain, read = put("plain")
    assert plain == _metadata("plain")
    assert read["source_modified_at"] is None
    assert not {"source_created_at", "source_author"} & read["metadata"].keys()

    epoch, _ = put("epoch", created_at="1970-01-01T00:00:00Z", source_author="ana@example.com")
    assert epoch == _metadata("epoch")
