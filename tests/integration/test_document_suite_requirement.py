"""Where a regression suite is required, every write of new text under a document
address the suite covers is refused with 409 `CHECKS_REQUIRED` until the suite holds
satisfied checks for that exact title and text, against a running server: an upsert, an
add, a title change, a restore, a bulk add, a move, an ingest job, a source's sync turn
and a worker's upload. A write that stores no new text (the same text again, a tag or
description change, a source's catalogue retag, a delete) is written, and a refused
write stores nothing.

Every call carries a token: a writer bot writes documents, a runner bot with `admin`
publishes the suite and records results, and a viewer reads a source's status. The
runner is scripted: every case passes unless the test names one that fails. No model is
called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). The server may enforce auth
or not; the in-process cases (an upsert, an ingest job and a sync turn run here, as the
workers the server under test does not run) use the authority this process is
configured for. The ingest case skips unless a configured extractor declares SQL.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import statistics
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.clients import gdrive
from server.code.app.index.pass_budget import PassBudget
from server.core import pg
from server.core.ch import get_client, sequential_reads, set_query_tag
from server.core.errors import ChecksRequiredError
from server.core.hashing import sha256_document_text
from server.core.secrets_at_rest import seal
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import catalog_tags, ingest_run, suite_checks, writes
from server.knowledge.app.extractors import available_formats
from server.knowledge.app.source_sync import run_sync
from server.knowledge.domain.source_fields import CATALOG_TAGS_KEY
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import ingestions
from server.knowledge.store import sources as sources_repo
from server.settings import settings
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration._source_states import stored_detail
from tests.integration._sources import CONFIG as SOURCE_CONFIG
from tests.integration._sources import seed_source
from tests.integration._suite_reads import SuiteReads
from tests.integration.test_source_worker_turn_ch import DIGEST as WORKER_DIGEST
from tests.integration.test_source_worker_turn_ch import HOME as WORKER_HOME
from tests.integration.test_source_worker_turn_ch import HOST as WORKER_HOST
from tests.integration.test_source_worker_turn_ch import WORKER, _assigned, _claimed, _upload
from tests.integration.test_source_worker_turn_ch import _post as _post_as
from tests.integration.test_source_worker_turn_ch import _shown as _worker_sync

NS = "handbook"
ELSEWHERE = "drafts"  # a namespace with no suite
SUITE = "handbook"
BASE = "https://docs.example.com/"
POLICY = BASE + "policies/refunds"
RUNBOOK = BASE + "policies/runbook"
PAGES = BASE + "pages/"
FREE = BASE + "notes/free"
TITLE = "Refunds"
TEXT = "A customer may ask for a refund within thirty days of delivery."
REVISED = "A customer may ask for a refund within sixty days of delivery."
CASES = [
    {
        "case_id": "refund-window",
        "kind": "expect",
        "prompt": "How long does a customer have to ask for a refund?",
        "expectation": "Thirty days from delivery.",
    },
    {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number on file."},
]
CONFIG = {"model": "scripted", "grader": "table"}
PEOPLE: dict[str, tuple[str, list[str]]] = {
    "writer": ("docs-bot", ["writer"]),
    "other-writer": ("import-bot", ["writer"]),
    "runner": ("suite-runner", ["admin"]),
    "viewer": ("docs-reader", ["viewer"]),
}


def _sha(title: str, text: str) -> str:
    """The hash a document row stores for `title` and `text`: the one results are
    recorded under."""
    return sha256_document_text(f"{title}\n{text}")


class _Space:
    """A fresh org with two namespaces and a token for each caller."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.org = unique_org("document-checks")
        self.tokens = {
            name: mint_token(
                subject=subject,
                org=self.org,
                namespaces=[NS, ELSEWHERE],
                roles=roles,
                ttl_seconds=900,
                is_service_account=True,
            )
            for name, (subject, roles) in PEOPLE.items()
        }
        # A viewer whose token reads one user's rows, below the whole namespace.
        self.tokens["narrowed"] = mint_token(
            subject="docs-reader",
            org=self.org,
            namespaces=[NS],
            roles=["viewer"],
            ttl_seconds=900,
            read_scope="own_user",
            read_user_id="u-1",
        )

    def post(
        self, op: str, body: dict[str, Any], who: str = "writer", ns: str = NS
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.tokens[who]}"}
        scope = {"org": self.org, "namespace": ns}
        return self.http.post(f"/v1/{op}", json={**scope, **body}, headers=headers)

    def call(
        self, op: str, body: dict[str, Any], who: str = "writer", ns: str = NS
    ) -> dict[str, Any]:
        r = self.post(op, body, who, ns)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    def publish(
        self,
        *,
        required: bool | None = True,
        uris: tuple[str, ...] = (POLICY,),
        prefixes: tuple[str, ...] = (PAGES,),
        cases: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Publish the suite's next revision over `uris` and `prefixes`."""
        head = self.call("knowledge.suites.get", {"suite": SUITE}, "runner")
        body: dict[str, Any] = {
            "suite": SUITE,
            "expected_revision": head["revision"],
            "memory_keys": [],
            "memory_key_prefixes": [],
            "source_uris": list(uris),
            "source_uri_prefixes": list(prefixes),
            "cases": CASES if cases is None else cases,
        }
        if required is not None:
            body["required"] = required
        out = self.call("knowledge.suites.publish", body, "runner")
        assert out["written"] is True, out
        return out

    def record(self, uri: str, sha: str, failing: str = "") -> None:
        """The scripted runner: every case of the current revision passes for the text
        `sha` of the document at `uri`, but the case `failing` when one is named."""
        head = self.call("knowledge.suites.get", {"suite": SUITE}, "runner")
        body = {
            "suite": SUITE,
            "revision": head["revision"],
            "source_uri": uri,
            "content_sha256": sha,
            "outcomes": [
                {
                    "case_id": c["case_id"],
                    "candidate": "fail" if c["case_id"] == failing else "pass",
                }
                for c in head["cases"]
            ],
            "config": CONFIG,
        }
        self.call("knowledge.suites.submit_results", body, "runner")

    def write(self, uri: str, text: str = TEXT, title: str = TITLE, ns: str = NS) -> None:
        self.call("knowledge.upsert", {"source_uri": uri, "title": title, "content": text}, ns=ns)

    def get(self, uri: str, ns: str = NS) -> dict[str, Any]:
        return self.call("knowledge.get", {"source_uri": uri}, ns=ns)


@pytest.fixture
def space(control_plane_url: str) -> Iterator[_Space]:
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        yield _Space(http)


def _held(r: httpx.Response, *uris: str, revision: int = 1) -> dict[str, Any]:
    """The detail of a suite's refusal that holds the documents at `uris`, in order."""
    assert r.status_code == 409, f"{r.status_code} {r.text[:400]}"
    detail: dict[str, Any] = r.json()["detail"]
    assert detail["code"] == "CHECKS_REQUIRED", detail
    assert (detail["category"], detail["retryable"]) == ("input", False), detail
    assert detail["held_total"] == len(uris), detail
    assert [e["source_uri"] for e in detail["held"]] == list(uris), detail
    for entry in detail["held"]:
        assert (entry["suite"], entry["revision"]) == (SUITE, revision), entry
    return detail


def _stored(ch_client: Any, org: str) -> dict[str, int]:
    """How many rows the org holds in each table a document write stores into."""
    return {
        table: int(
            ch_client.query(
                f"SELECT count() FROM loom.{table} WHERE org = {{org:String}}",
                parameters={"org": org},
            ).result_rows[0][0]
        )
        for table in ("documents", "chunks", "document_blobs")
    }


def test_upsert_is_refused_then_written_after_results(space: _Space) -> None:
    """Fails when an upsert of unchecked text under a covered address is written, when
    the refusal does not name the hash results are recorded under, or when the same
    upsert is still refused once the suite holds passing results for that hash."""
    published = space.publish()
    assert (published["revision"], published["required"]) == (1, True)
    body = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    sha = _sha(TITLE, TEXT)

    detail = _held(space.post("knowledge.upsert", body), POLICY)
    assert detail["held"] == [
        {
            "source_uri": POLICY,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "drifted": 0,
            "content_sha256": sha,
        }
    ]
    for part in (POLICY, f"'{SUITE}'", sha, "knowledge.suites.submit_results", "source_uri"):
        assert part in detail["message"], detail["message"]
    assert space.get(POLICY)["found"] is False
    # An address under a prefix of the selection is held too; one outside it is written.
    _held(
        space.post("knowledge.upsert", {**body, "source_uri": PAGES + "returns"}), PAGES + "returns"
    )
    space.write(FREE)

    space.record(POLICY, sha)
    assert space.call("knowledge.upsert", body)["chunks_created"] >= 1
    got = space.get(POLICY)
    assert (got["found"], got["content"], got["content_sha256"]) == (True, TEXT, sha)

    # The same text again stores no new text; a revised text and a new title are held.
    space.call("knowledge.upsert", body)
    held = _held(space.post("knowledge.upsert", {**body, "content": REVISED}), POLICY)
    assert held["held"][0]["content_sha256"] == _sha(TITLE, REVISED)
    _held(space.post("knowledge.upsert", {**body, "title": "Refund policy"}), POLICY)
    assert space.get(POLICY)["content"] == TEXT
    # A tag change and a delete store no text.
    edit = {"source_uri": POLICY, "tags": ["policy"]}
    assert space.call("knowledge.update_metadata", edit)["updated"] is True
    assert space.call("knowledge.delete", {"source_uri": POLICY})["deleted"] is True


def test_add_update_restore_and_move_onto_a_covered_address_are_refused(space: _Space) -> None:
    """Fails when `knowledge.add`, a title change, a restore or a move stores unchecked
    text under a covered address, or when a move with one held document moves another."""
    titled, gone, moved = PAGES + "titled", PAGES + "gone", PAGES + "moved"
    space.write(titled, title="Old title")
    space.write(gone)
    assert space.call("knowledge.delete", {"source_uri": gone})["deleted"] is True
    space.write(moved, ns=ELSEWHERE)
    space.write(FREE, ns=ELSEWHERE)
    space.publish()

    added = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    assert _held(space.post("knowledge.add", added), POLICY)["held"][0]["content_sha256"] == _sha(
        TITLE, TEXT
    )
    assert space.get(POLICY)["found"] is False

    # The hash covers the title: a new title is new text, a new description is not.
    retitled = space.post("knowledge.update_metadata", {"source_uri": titled, "title": "New title"})
    assert _held(retitled, titled)["held"][0]["content_sha256"] == _sha("New title", TEXT)
    described = {"source_uri": titled, "description": "Where returns are explained."}
    assert space.call("knowledge.update_metadata", described)["updated"] is True
    assert space.get(titled)["title"] == "Old title"

    _held(space.post("knowledge.restore", {"source_uri": gone}), gone)
    assert space.get(gone)["found"] is False

    # The suite of the namespace the documents go to holds one: none moves.
    move = {"to_namespace": NS, "source_uris": [FREE, moved]}
    _held(space.post("knowledge.move", move, ns=ELSEWHERE), moved)
    for uri in (FREE, moved):
        assert space.get(uri, ns=ELSEWHERE)["found"] is True
        assert space.get(uri)["found"] is False

    # Each goes through once the suite holds passing results for its text.
    for uri, sha in ((gone, _sha(TITLE, TEXT)), (moved, _sha(TITLE, TEXT))):
        space.record(uri, sha)
    assert space.call("knowledge.restore", {"source_uri": gone})["restored"] is True
    out = space.call("knowledge.move", move, ns=ELSEWHERE)
    assert sorted((r["source_uri"], r["moved"]) for r in out["results"]) == [
        (FREE, True),
        (moved, True),
    ]


def test_bulk_add_writes_the_rest_and_lists_the_held_addresses(space: _Space) -> None:
    """Fails when a bulk add stores a held entry, drops an entry no suite holds, or
    answers a held entry without the hash results are recorded under."""
    space.publish()
    entries = [
        {"source_uri": FREE, "title": TITLE, "content": TEXT},
        {"source_uri": POLICY, "title": TITLE, "content": TEXT},
        {"source_uri": PAGES + "returns", "title": "Returns", "content": REVISED},
    ]
    out = space.call("knowledge.bulk_add", {"entries": entries})
    assert [w["source_uri"] for w in out["written"]] == [FREE]
    assert out["skipped_checks_required"] == [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "drifted": 0,
            "content_sha256": sha,
        }
        for uri, sha in ((POLICY, _sha(TITLE, TEXT)), (PAGES + "returns", _sha("Returns", REVISED)))
    ]
    assert space.get(FREE)["found"] is True
    assert space.get(POLICY)["found"] is False and space.get(PAGES + "returns")["found"] is False

    space.record(POLICY, _sha(TITLE, TEXT))
    again = space.call("knowledge.bulk_add", {"entries": entries})
    assert sorted(w["source_uri"] for w in again["written"]) == [FREE, POLICY]
    assert [h["source_uri"] for h in again["skipped_checks_required"]] == [PAGES + "returns"]


def test_two_writers_of_one_covered_address_are_both_held(space: _Space, ch_client: Any) -> None:
    """Two writers send different unchecked texts for one covered address at once.
    Fails when either is written, or when one's refusal names the other's hash."""
    space.publish()
    before = _stored(ch_client, space.org)
    texts = {"writer": TEXT, "other-writer": REVISED}
    together = threading.Barrier(len(texts))

    def send(who: str) -> httpx.Response:
        together.wait(timeout=30)
        body = {"source_uri": POLICY, "title": TITLE, "content": texts[who]}
        return space.post("knowledge.upsert", body, who)

    with ThreadPoolExecutor(max_workers=len(texts)) as pool:
        answers = dict(zip(texts, pool.map(send, texts), strict=True))
    for who, text in texts.items():
        assert _held(answers[who], POLICY)["held"][0]["content_sha256"] == _sha(TITLE, text)
    assert space.get(POLICY)["found"] is False
    assert _stored(ch_client, space.org) == before


def test_a_requirement_with_a_document_selection_is_published(space: _Space) -> None:
    """Fails when a required suite that selects documents is refused, or when turning
    the requirement on or off over a document selection is not served by `get`."""
    first = space.publish(required=False)
    assert (first["revision"], first["required"]) == (1, False)
    space.write(POLICY)  # not required: written unchecked
    second = space.publish(required=True)
    assert (second["revision"], second["required"]) == (2, True)
    head = space.call("knowledge.suites.get", {"suite": SUITE}, "runner")
    assert (head["required"], head["source_uris"], head["source_uri_prefixes"]) == (
        True,
        [POLICY],
        [PAGES],
    )
    # The stored text is the head's: writing it again passes; new text is held.
    space.write(POLICY)
    body = {"source_uri": POLICY, "title": TITLE, "content": REVISED}
    _held(space.post("knowledge.upsert", body), POLICY, revision=2)
    space.publish(required=False)
    space.write(POLICY, REVISED)


def test_removing_an_address_from_a_required_suite_is_audited(space: _Space) -> None:
    """Fails when a publish that takes an address or an address prefix out of a
    required suite leaves no `knowledge.suites.requirement` row naming it, or when the
    address is still held afterwards."""
    space.publish(uris=(POLICY, RUNBOOK))
    space.publish(uris=(POLICY,))
    space.publish(uris=(POLICY,), prefixes=())

    listed = space.call(
        "audit.list", {"event_type": "knowledge.suites.requirement", "limit": 100}, "runner"
    )
    rows = sorted((json.loads(r["subject"]) for r in listed["rows"]), key=lambda s: s["revision"])
    assert {r["actor"] for r in listed["rows"]} == {"process:suite-runner"}

    def row(revision: int, was: bool, **removed: Any) -> dict[str, Any]:
        return {
            "suite": SUITE,
            "revision_before": revision - 1,
            "revision": revision,
            "required_before": was,
            "required": True,
            "keys_removed": [],
            "prefixes_removed": [],
            "addresses_removed": [],
            "address_prefixes_removed": [],
            "cases_removed": 0,
            **removed,
        }

    assert rows == [
        row(1, False),
        row(2, True, addresses_removed=[RUNBOOK]),
        row(3, True, address_prefixes_removed=[PAGES]),
    ]
    space.write(RUNBOOK)
    space.write(PAGES + "returns")
    body = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    _held(space.post("knowledge.upsert", body), POLICY, revision=3)


def test_a_refusal_leaves_no_live_chunk(space: _Space, ch_client: Any) -> None:
    """A refused revision of a stored document stores nothing: no document row, no
    chunk and no original, and the stored revision is still read and found by search."""
    space.write(POLICY)
    space.publish()
    before = _stored(ch_client, space.org)
    body = {
        "source_uri": POLICY,
        "title": TITLE,
        "content": REVISED,
        "original_bytes_b64": base64.b64encode(b"%PDF-1.7 sixty days").decode(),
        "original_filename": "refunds.pdf",
        "blob_content_type": "application/pdf",
    }
    _held(space.post("knowledge.upsert", body), POLICY)
    assert _stored(ch_client, space.org) == before
    assert space.get(POLICY)["content"] == TEXT
    hits = space.call("knowledge.search", {"query": "refund within thirty days"})["results"]
    assert [h["source_uri"] for h in hits] == [POLICY]
    assert "sixty" not in json.dumps(hits)


def test_a_worker_put_a_suite_holds_answers_the_refusal_and_stores_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A worker's upload for a source assigned to it, at an address a required suite
    covers. Fails when the put stores a document row, a chunk or an original, when its
    refusal lacks the address or the hash results are recorded under, or when the same
    put is still refused once the suite holds passing results for that hash."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "document-checks-put"
    )
    runner = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject="runner")
    at = {"org": org, "namespace": WORKER_HOME}
    turn = _claimed(control_plane_url, worker, org)
    copies = f"source-doc:{turn['source']['source_id']}:"
    _require_over(control_plane_url, runner, org, [copies])

    text = f"# {TITLE}\n\n{TEXT}"
    put = {**at, "name": "notes", "claim": turn["claim"], **_upload("page-1", text)}
    refused = _post_as(control_plane_url, worker, "knowledge.source.worker.put", put)
    uri = copies + hashlib.sha256(b"page-1").hexdigest()
    sha = _sha(put["title"], text)
    assert _held(refused, uri)["held"] == [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "drifted": 0,
            "content_sha256": sha,
        }
    ]
    assert _stored(ch_client, org) == {"documents": 0, "chunks": 0, "document_blobs": 0}

    _record_passing(control_plane_url, runner, org, uri, sha)
    again = _post_as(control_plane_url, worker, "knowledge.source.worker.put", put)
    assert again.status_code == 200, again.text[:400]
    assert (again.json()["status"], again.json()["source_uri"]) == ("stored", uri)
    got = _post_as(control_plane_url, runner, "knowledge.get", {**at, "source_uri": uri})
    assert got.status_code == 200 and got.json()["content_sha256"] == sha, got.text[:400]


def _require_over(base: str, runner: str, org: str, prefixes: list[str]) -> None:
    """Publish the required suite of the worker's namespace over the addresses that
    start with `prefixes`."""
    suite = {
        "org": org,
        "namespace": WORKER_HOME,
        "suite": SUITE,
        "expected_revision": 0,
        "memory_keys": [],
        "memory_key_prefixes": [],
        "source_uris": [],
        "source_uri_prefixes": prefixes,
        "cases": CASES,
        "required": True,
    }
    published = _post_as(base, runner, "knowledge.suites.publish", suite)
    assert published.status_code == 200 and published.json()["written"] is True, published.text


def _record_passing(base: str, runner: str, org: str, uri: str, sha: str) -> None:
    """The scripted runner: every case passes for the text `sha` of the copy at `uri`."""
    results = {
        "org": org,
        "namespace": WORKER_HOME,
        "suite": SUITE,
        "revision": 1,
        "source_uri": uri,
        "content_sha256": sha,
        "outcomes": [{"case_id": c["case_id"], "candidate": "pass"} for c in CASES],
        "config": CONFIG,
    }
    recorded = _post_as(base, runner, "knowledge.suites.submit_results", results)
    assert recorded.status_code == 200, recorded.text[:400]


def _copy_uri(source_id: str, document_id: str) -> str:
    return f"source-doc:{source_id}:{hashlib.sha256(document_id.encode()).hexdigest()}"


def _commit_turn(
    base: str, worker: str, at: dict[str, Any], claim: str, seq: int, **more: Any
) -> httpx.Response:
    """A commit of the turn `claim`, past the namespace's rate limit and past a sources
    lease another write of the namespace holds."""
    body = {**at, "claim": claim, "seq": seq, **more}
    for _ in range(5):
        r = past_rate_limit_sync(
            lambda: _post_as(base, worker, "knowledge.source.worker.commit", body)
        )
        if r.status_code != 503 or r.json()["detail"].get("code") != "OVERLOADED":
            break
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    assert r.status_code == 200 and r.json()["status"] == "ok", r.text[:400]
    return r


def test_an_assigned_sources_status_lists_the_put_a_suite_holds(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A worker's upload a required suite holds is listed on the source's status. Fails
    when a viewer's `knowledge.source.list` does not show the copy's address, the suite
    and the hash results are recorded under after the refusal, or still lists the
    document once the same put was stored."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "document-checks-listed"
    )
    runner = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject="runner")
    viewer = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": WORKER_HOME, "name": "notes"}
    turn = _claimed(control_plane_url, worker, org)
    source_id = turn["source"]["source_id"]
    _require_over(control_plane_url, runner, org, [f"source-doc:{source_id}:"])
    before = _worker_sync(control_plane_url, viewer, org)
    assert (before["checks_held"], before["checks_held_total"]) == ([], 0)

    text = f"# {TITLE}\n\n{TEXT}"
    put = {**at, "claim": turn["claim"], **_upload("page-1", text)}
    uri, sha = _copy_uri(source_id, "page-1"), _sha(put["title"], text)
    _held(_post_as(control_plane_url, worker, "knowledge.source.worker.put", put), uri)
    held = {
        "source_uri": uri,
        "suite": SUITE,
        "revision": 1,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": sha,
    }
    listed = _worker_sync(control_plane_url, viewer, org)
    assert (listed["checks_held"], listed["checks_held_total"]) == ([held], 1)
    inspected = _post_as(control_plane_url, viewer, "knowledge.source.inspect", at)
    assert inspected.status_code == 200, inspected.text[:400]
    assert inspected.json()["sync"]["checks_held"] == [held]
    # The record names the address and the hash, never the document's id, title or text.
    state = _source_state(ch_client, org, "notes")
    assert list(state["checks_held"]) == [uri.rsplit(":", 1)[1]]
    stored = json.dumps(state)
    assert all(secret not in stored for secret in ("page-1", put["title"], TEXT))

    _record_passing(control_plane_url, runner, org, uri, sha)
    again = _post_as(control_plane_url, worker, "knowledge.source.worker.put", put)
    assert again.status_code == 200 and again.json()["status"] == "stored", again.text[:400]
    after = _worker_sync(control_plane_url, viewer, org)
    assert (after["checks_held"], after["checks_held_total"]) == ([], 0)
    assert "checks_held" not in _source_state(ch_client, org, "notes")


def _source_state(ch_client: Any, org: str, name: str) -> dict[str, Any]:
    """The stored sync detail of the worker namespace's source `name`."""
    return stored_detail(ch_client, org, WORKER_HOME, name)


def test_a_document_that_leaves_the_listing_leaves_the_record(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A held document the source holds no copy of, which the upstream then drops. Fails
    when no entry is recorded for it, when the full listing whose put held it drops it,
    or when the next full listing that completes without a put of it keeps it."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "document-checks-left"
    )
    runner = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject="runner")
    writer = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["writer"], subject="wes")
    viewer = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": WORKER_HOME, "name": "notes"}
    turn = _claimed(control_plane_url, worker, org)
    assert turn["source"]["full"] is True
    source_id = turn["source"]["source_id"]
    _require_over(control_plane_url, runner, org, [f"source-doc:{source_id}:"])
    put = {**at, "claim": turn["claim"], **_upload("page-1", f"# {TITLE}\n\n{TEXT}")}
    uri = _copy_uri(source_id, "page-1")
    _held(_post_as(control_plane_url, worker, "knowledge.source.worker.put", put), uri)
    done = {"done": True, "listing": "complete", "counts": {"listed": 1, "failed": 1}}
    _commit_turn(control_plane_url, worker, at, turn["claim"], 1, **done)
    # The listing that held the document keeps its entry.
    kept = _worker_sync(control_plane_url, viewer, org)
    assert [e["source_uri"] for e in kept["checks_held"]] == [uri]
    assert kept["checks_held_total"] == 1 and kept["last_full_at"]

    asked = _post_as(control_plane_url, writer, "knowledge.source.sync_now", {**at, "full": True})
    assert asked.status_code == 200, asked.text[:400]
    second = _claimed(control_plane_url, worker, org)
    assert second["source"]["full"] is True
    # The upstream no longer lists the document: the turn sends no put for it.
    _commit_turn(control_plane_url, worker, at, second["claim"], 1, done=True, listing="complete")
    after = _worker_sync(control_plane_url, viewer, org)
    assert (after["checks_held"], after["checks_held_total"]) == ([], 0)
    assert not {"checks_held", "checks_held_over"} & _source_state(ch_client, org, "notes").keys()


# The held puts each source sends at once, and how many a commit follows. Two sources
# send 24 calls together: inside the burst of 40 the namespace's bucket for a worker's
# writes holds, so the calls overlap instead of waiting on the limiter.
STRESS_PUTS, STRESS_BATCH = 10, 5


@pytest.mark.slow
def test_held_puts_and_commits_of_two_sources_lose_no_checkpoint(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Two assigned sources of one namespace send held puts and commits at once: every
    record write and every commit takes the namespace's one sources lease. Fails when a
    put is answered anything but the suite's refusal, when a record write overwrites a
    commit's checkpoint or `turn_seq`, or when the same puts sent again one at a time
    leave an entry out."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "document-checks-two"
    )
    host = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject=WORKER_HOST)
    second = {
        "org": org,
        "namespace": WORKER_HOME,
        "name": "wiki",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "wiki-1",
        "generation": 1,
        "profile_digest": WORKER_DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}],
    }
    made = _post_as(control_plane_url, host, "knowledge.source.worker_assign", second)
    assert made.status_code == 200, made.text[:300]
    runner = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject="runner")
    turns = [_claimed(control_plane_url, worker, org) for _ in range(2)]
    assert sorted(turn["source"]["name"] for turn in turns) == ["notes", "wiki"]
    _require_over(
        control_plane_url, runner, org, [f"source-doc:{t['source']['source_id']}:" for t in turns]
    )

    def put(turn: dict[str, Any], n: int) -> httpx.Response:
        name = turn["source"]["name"]
        body = {
            "org": org,
            "namespace": WORKER_HOME,
            "name": name,
            "claim": turn["claim"],
            **_upload(f"page-{n}", f"# Page {n} of {name}\n\n{TEXT}"),
        }
        return past_rate_limit_sync(
            lambda: _post_as(control_plane_url, worker, "knowledge.source.worker.put", body)
        )

    def commit(turn: dict[str, Any], seq: int) -> httpx.Response:
        at = {"org": org, "namespace": WORKER_HOME, "name": turn["source"]["name"]}
        return _commit_turn(
            control_plane_url, worker, at, turn["claim"], seq, checkpoint=f"cursor-{seq}"
        )

    def listing(turn: dict[str, Any]) -> list[int]:
        """The source's puts in batches, each batch sent at once with its commit."""
        answers: list[int] = []
        with ThreadPoolExecutor(max_workers=STRESS_BATCH + 1) as lane:
            for seq, first in enumerate(range(0, STRESS_PUTS, STRESS_BATCH), start=1):
                puts = [lane.submit(put, turn, n) for n in range(first, first + STRESS_BATCH)]
                committed = lane.submit(commit, turn, seq)
                answers += [sent.result().status_code for sent in puts]
                committed.result()
        return answers

    with ThreadPoolExecutor(max_workers=2) as both:
        for answers in both.map(listing, turns):
            assert answers == [409] * STRESS_PUTS, answers
    last = STRESS_PUTS // STRESS_BATCH
    for turn in turns:
        state = _source_state(ch_client, org, turn["source"]["name"])
        assert (state["checkpoint"], state["turn_seq"]) == (f"cursor-{last}", last), state
    # A record the busy lease kept out is written by the next put of its document.
    for turn in turns:
        for n in range(STRESS_PUTS):
            assert put(turn, n).status_code == 409
        state = _source_state(ch_client, org, turn["source"]["name"])
        addresses = {
            _copy_uri(turn["source"]["source_id"], f"page-{n}") for n in range(STRESS_PUTS)
        }
        assert {entry["source_uri"] for entry in state["checks_held"].values()} == addresses
        assert (state["checkpoint"], state["turn_seq"]) == (f"cursor-{last}", last), state
    assert _stored(ch_client, org) == {"documents": 0, "chunks": 0, "document_blobs": 0}


# ---------------------------------------------------------------- in this process


@pytest.fixture
async def connected() -> AsyncIterator[Any]:
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield ch
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


def _input(org: str, uri: str, text: str, **more: Any) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=org, namespace=NS, source_uri=uri, title=TITLE, content=text, **more
    )


async def test_a_refused_upsert_writes_no_chunk_and_calls_no_embedder(
    space: _Space, connected: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held upsert embeds its text or stores a chunk, a document row or
    its original before it is refused. The same upsert, once results are recorded,
    embeds and stores all three, so the probes see a write."""
    space.publish()
    embedder = writes.get_embedder()
    embedded: list[int] = []

    class _Counting:
        """The embedder, counting its embed calls; its token count and limits as they are."""

        def __getattr__(self, name: str) -> Any:
            return getattr(embedder, name)

        async def embed(self, text: str) -> list[float]:
            embedded.append(1)
            return await embedder.embed(text)

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            embedded.append(len(texts))
            return await embedder.embed_many(texts)

    monkeypatch.setattr(writes, "get_embedder", lambda: _Counting())
    original = {
        "original_bytes_b64": base64.b64encode(b"%PDF-1.7 thirty days").decode(),
        "original_filename": "refunds.pdf",
        "blob_content_type": "application/pdf",
    }
    request = _input(space.org, POLICY, TEXT, **original)
    with pytest.raises(ChecksRequiredError) as refused:
        await writes.handle_knowledge_upsert(request)
    assert [h.content_sha256 for h in refused.value.held] == [_sha(TITLE, TEXT)]
    assert embedded == []
    assert _stored(ch_client, space.org) == {"documents": 0, "chunks": 0, "document_blobs": 0}

    space.record(POLICY, _sha(TITLE, TEXT))
    await writes.handle_knowledge_upsert(request)
    assert embedded != []
    stored = _stored(ch_client, space.org)
    assert stored["documents"] == 1 and stored["chunks"] >= 1 and stored["document_blobs"] == 1


SQL = (
    b"-- Refund requests are kept for 30 days.\n"
    b"CREATE TABLE refunds (id UInt64, asked DateTime) ENGINE = MergeTree ORDER BY id\n"
    b"TTL asked + INTERVAL 30 DAY;\n"
)


async def test_an_ingest_onto_a_covered_address_fails_its_job_with_the_refusal(
    space: _Space, connected: Any, ch_client: Any
) -> None:
    """`knowledge.ingest` answers its job before the text exists, so the job carries the
    refusal. Fails when a held job publishes or stores a chunk, when its status lacks
    the code `checks_required`, the address or the hash results are recorded under,
    when the status names the suite's state (every reader of the job is served it), or
    when the same upload is still held once the suite holds passing results."""
    if "sql" not in await available_formats():
        pytest.skip("no configured document extractor declares sql")
    space.publish()
    uri = PAGES + "retention"
    up = space.http.post(
        "/v1/knowledge.upload",
        params={
            "org": space.org,
            "namespace": NS,
            "filename": "retention.sql",
            "sha256": hashlib.sha256(SQL).hexdigest(),
        },
        content=SQL,
        headers={"Authorization": f"Bearer {space.tokens['writer']}"},
    )
    assert up.status_code == 201, up.text[:400]
    # The upload's own bytes are stored before any job: the held job adds nothing.
    uploaded = _stored(ch_client, space.org)
    assert uploaded == {"documents": 0, "chunks": 0, "document_blobs": 1}
    ingest = {
        "upload_id": up.json()["upload_id"],
        "source_uri": uri,
        "title": "Retention",
        "options": {"sql_dialect": "clickhouse"},
    }

    async def run() -> dict[str, Any]:
        """One ingest of the upload, its job run here as a worker pass runs one, and
        the status the op then answers."""
        job = space.call("knowledge.ingest", ingest)
        taken = await ingestions.get_ingestion(space.org, NS, job["ingestion_id"])
        assert taken is not None
        assert await ingest_run.take_and_run(taken) is not None
        return space.call("knowledge.ingest_status", {"ingestion_id": job["ingestion_id"]})

    held = await run()
    assert (held["state"], held["error_code"]) == ("failed", "checks_required"), held
    message = held["error_message"]
    [sha] = re.findall(r"\b[0-9a-f]{64}\b", message)
    for part in (f"'{uri}'", f"'{SUITE}'", "(revision 1)", "knowledge.suites.submit_results"):
        assert part in message, message
    assert not any(state in message for state in ("missing", "failed", "outdated")), message
    assert space.get(uri)["found"] is False
    assert _stored(ch_client, space.org) == uploaded

    space.record(uri, sha)
    published = await run()
    assert (published["state"], published["error_code"]) == ("ready", ""), published
    assert space.get(uri)["content_sha256"] == sha
    stored = _stored(ch_client, space.org)
    assert stored["documents"] == 1 and stored["chunks"] >= 1 and stored["document_blobs"] == 2


FOLDER = SOURCE_CONFIG["folder_ids"][0]
DRIVE = "https://docs.example.com/document/d/"
SOURCE = "handbook-drive"


class _Drive:
    """A shared-folder store of native documents, every answer written here: the file
    `Page n` holds the nth text. `exported` names each file whose text a turn fetched."""

    def __init__(self, texts: list[str]) -> None:
        ids = sorted(f"1{uuid.uuid4().hex}" for _ in texts)
        self.files = dict(zip(ids, texts, strict=True))
        self.exported: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def uris(self) -> list[str]:
        """The address of each file's document, in the order of the texts."""
        return [f"{DRIVE}{file_id}/edit" for file_id in self.files]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = [
                {
                    "id": file_id,
                    "name": f"Page {n}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": f"2026-01-0{n}T00:00:00.000Z",
                    "webViewLink": f"{DRIVE}{file_id}/edit",
                }
                for n, file_id in enumerate(self.files, start=1)
            ]
            return httpx.Response(200, json={"files": listed})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in self.files:
            self.exported.append(file_id)
            return httpx.Response(200, text=self.files[file_id])
        return httpx.Response(404)


@pytest.fixture
async def synced(
    space: _Space, connected: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    """Call it with a store: it registers a shared-folder source of the space's
    namespace over the store and answers the function that runs one sync turn of the
    source in this process and returns the pass's result."""
    stores: list[_Drive] = []

    async def token(account: Any) -> str:
        return "tok"

    def register(drive: _Drive) -> Any:
        key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
        credential = seal("knowledge_sources.credential", key)
        seed_source(ch_client, space.org, NS, SOURCE, credential=credential)
        monkeypatch.setattr(gdrive, "access_token", token)
        monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
        stores.append(drive)

        async def turn() -> Any:
            drive.exported.clear()
            return await run_sync(org=space.org, namespace=NS, only=SOURCE)

        return turn

    yield register
    for drive in stores:
        await drive.client.aclose()


def _status(space: _Space, who: str = "viewer") -> dict[str, Any]:
    """The source's sync block as `knowledge.source.list` serves it to `who`;
    `knowledge.source.inspect` serves the same held files."""
    [entry] = space.call("knowledge.source.list", {}, who)["sources"]
    inspected = space.call("knowledge.source.inspect", {"name": SOURCE}, who)
    for field in ("checks_held", "checks_held_total"):
        assert inspected["sync"][field] == entry["sync"][field], field
    sync: dict[str, Any] = entry["sync"]
    return sync


def _page(n: int, word: str) -> str:
    return f"# Page {n}\n\nThe {word} desk answers refund questions.\n"


async def test_a_sync_records_the_held_file_and_writes_the_others(
    space: _Space, synced: Any
) -> None:
    """A sync turn over three files, one at an address the required suite covers. Fails
    when the held file is written or fails the turn, when another file is not written,
    when the next turn fetches the held file again, or when the first turn after
    results are recorded for its hash does not write it."""
    drive = _Drive([_page(1, "north"), _page(2, "south"), _page(3, "west")])
    turn = synced(drive)
    free_a, covered, free_b = drive.uris()
    space.publish(uris=(covered,), prefixes=())

    first = await turn()
    assert (first.changed, first.failed, first.checks_held) == (2, 0, 1), first.turns
    assert sorted(drive.exported) == sorted(drive.files)
    assert space.get(free_a)["found"] is True and space.get(free_b)["found"] is True
    assert space.get(covered)["found"] is False
    sync = _status(space)
    assert (sync["status"], sync["changed"], sync["checks_held_total"]) == ("ok", 2, 1), sync
    assert sync["unconverted_reasons"] == {"write_refused:CHECKS_REQUIRED": 1}
    [held] = sync["checks_held"]
    sha = held["content_sha256"]
    assert held == {
        "source_uri": covered,
        "suite": SUITE,
        "revision": 1,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": sha,
    }
    assert len(sha) == 64

    # While it is held the file costs no fetch, and the turn still ends ok.
    second = await turn()
    assert (second.changed, second.failed, second.checks_held) == (0, 0, 1), second.turns
    assert drive.exported == []
    assert _status(space)["checks_held"] == [held]

    # The hash the status lists is the one results are recorded under: the next turn
    # writes the file, and its row stores that hash.
    space.record(covered, sha)
    third = await turn()
    assert (third.changed, third.failed, third.checks_held) == (1, 0, 0), third.turns
    got = space.get(covered)
    assert (got["found"], got["content_sha256"]) == (True, sha)
    assert sha == _sha(got["title"], got["content"])
    after = _status(space)
    assert (after["checks_held"], after["checks_held_total"]) == ([], 0)


async def test_the_source_status_lists_the_held_files_with_their_hashes(
    space: _Space, synced: Any
) -> None:
    """Fails when `knowledge.source.list` or `inspect` does not serve a viewer each held
    file by address with the suite, its revision, the state and counts of the file's
    text and the hash results are recorded under, when a turn does not bring a record
    up to the results recorded since, or when a token narrowed below the namespace
    reads a state or a count."""
    drive = _Drive([_page(1, "north"), _page(2, "south")])
    turn = synced(drive)
    failed_uri, missing_uri = drive.uris()
    space.publish(uris=(), prefixes=(DRIVE,))

    first = await turn()
    assert (first.changed, first.failed, first.checks_held) == (0, 0, 2), first.turns
    listed = _status(space)
    assert [e["source_uri"] for e in listed["checks_held"]] == [failed_uri, missing_uri]
    shas = {e["source_uri"]: e["content_sha256"] for e in listed["checks_held"]}
    assert len(set(shas.values())) == 2 and all(len(sha) == 64 for sha in shas.values())

    # A recorded failure is the record's state after the next turn; the file stays held.
    space.record(failed_uri, shas[failed_uri], failing="card-number")
    second = await turn()
    assert (second.changed, second.checks_held) == (0, 2), second.turns
    assert drive.exported == []
    entries = [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": state,
            "passed": passed,
            "failed": failed,
            "unavailable": 0,
            "drifted": 0,
            "content_sha256": shas[uri],
        }
        for uri, state, passed, failed in (
            (failed_uri, "failed", 1, 1),
            (missing_uri, "missing", 0, 0),
        )
    ]
    viewer = _status(space)
    assert (viewer["checks_held"], viewer["checks_held_total"]) == (entries, 2)
    narrowed = _status(space, "narrowed")
    withheld = {"state": "", "passed": None, "failed": None, "unavailable": None, "drifted": None}
    assert narrowed["checks_held"] == [{**entry, **withheld} for entry in entries]
    assert narrowed["checks_held_total"] == 2


async def _live(org: str, uris: list[str]) -> dict[str, documents_repo.DocumentRow]:
    """The live document at each of `uris`, as the store reads it under this authority."""
    with sequential_reads():
        rows = await documents_repo.get_many_by_uris(org, NS, uris)
    assert sorted(d.source_uri for d in rows) == sorted(uris)
    return {d.source_uri: d for d in rows}


def _same_text_later(now: documents_repo.DocumentRow, was: documents_repo.DocumentRow) -> bool:
    """`now` is `was` written again over itself: a later version of the same document,
    title, text, hash and metadata but for the managed tags it lists, by the same
    writer."""
    kept = ("title", "content", "content_sha256", "doc_id", "actor", "revision")

    def facts(d: documents_repo.DocumentRow) -> dict[str, Any]:
        return {k: v for k, v in json.loads(d.metadata or "{}").items() if k != CATALOG_TAGS_KEY}

    return (
        now.version > was.version
        and all(getattr(now, f) == getattr(was, f) for f in kept)
        and facts(now) == facts(was)
    )


async def _retag(src: Any, repo_tag: str) -> catalog_tags.RetagResult:
    """A full scan of the source's copies by the catalogue retag, bringing them to
    `repo_tag`."""
    owner = catalog_tags.source_owner(src)
    assert owner is not None
    [read] = await catalog_tags.wanted_of([owner])
    wanted = dataclasses.replace(read, repo_tag=repo_tag)
    now = time.monotonic()
    return await catalog_tags.retag(owner, wanted, None, PassBudget(now, now + 600))


async def test_a_repository_retag_is_stored_with_and_without_a_required_suite(
    space: _Space, synced: Any
) -> None:
    """A sync turn writes a source's documents, then the catalogue retag
    (`catalog_tags.retag`) brings them to a repository tag. Fails when the retag stores
    no row (the store refuses a live row its admission does not name), takes off a tag
    it did not stamp, changes a title, a text or a hash, writes a document that already
    carries the tag, or is held by a required suite whose results for the text the
    document already holds failed."""
    drive = _Drive([_page(1, "north"), _page(2, "south")])
    turn = synced(drive)
    uris = drive.uris()
    first = await turn()
    assert (first.changed, first.failed) == (2, 0), first.turns
    src = await sources_repo.get_source(space.org, NS, SOURCE)
    assert src is not None
    written = await _live(space.org, uris)
    assert not [t for d in written.values() for t in d.tags if t.startswith("repo:")]

    billing, payments = "repo:0123456789", "repo:abcdef0123"
    done = await _retag(src, billing)
    assert (done.rewritten, done.busy, done.pending) == (2, 0, False), done
    tagged = await _live(space.org, uris)
    for uri, was in written.items():
        assert tagged[uri].tags[0] == was.tags[0], tagged[uri].tags
        assert sorted(tagged[uri].tags) == sorted([*was.tags, billing]), tagged[uri].tags
        # A facet is found by its prefix: the stamp never lists one.
        assert billing not in json.loads(tagged[uri].metadata).get(CATALOG_TAGS_KEY, [])
        assert _same_text_later(tagged[uri], was), (tagged[uri], was)
    # Every document carries the tag: a second scan finds none to write.
    again_done = await _retag(src, billing)
    assert again_done.rewritten == 0, again_done
    again = await _live(space.org, uris)
    assert {u: d.version for u, d in again.items()} == {u: d.version for u, d in tagged.items()}

    # A required suite covers every address of the source, and its results for the text
    # each document holds failed: the retag stores no new text and is written.
    space.publish(uris=(), prefixes=(DRIVE,))
    pairs = [(uri, doc.content_sha256) for uri, doc in tagged.items()]
    for uri, sha in pairs:
        space.record(uri, sha, failing="card-number")
    with sequential_reads():
        checks = await suite_checks.for_documents(space.org, NS, pairs, required_only=True)
    assert {pair: check.state for pair, check in checks.items()} == dict.fromkeys(pairs, "failed")
    moved_done = await _retag(src, payments)
    assert (moved_done.rewritten, moved_done.busy) == (2, 0), moved_done
    moved = await _live(space.org, uris)
    for uri, was in tagged.items():
        expected = sorted([t for t in was.tags if t != billing] + [payments])
        assert sorted(moved[uri].tags) == expected, moved[uri].tags
        assert _same_text_later(moved[uri], was), (moved[uri], was)


async def test_a_write_reads_the_suites_once_and_adds_little(
    space: _Space, connected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read of the suites for a write to an address no required suite covers and
    no read of the result sets; for a covered address one more of the suites, for the
    covering revision's pins, and one of the result sets. Prints the median
    the read adds to `knowledge.upsert` and fails when it is above its bound."""
    space.publish()

    def free(n: int) -> KnowledgeUpsertInput:
        return _input(space.org, f"{BASE}notes/measured/{n}", f"measured {n} {uuid.uuid4().hex}")

    tag = f"document-gate-{uuid.uuid4().hex}"
    reads = SuiteReads(monkeypatch)
    set_query_tag(f"{tag}-free")
    await writes.handle_knowledge_upsert(free(-1))
    set_query_tag(f"{tag}-covered")
    with pytest.raises(ChecksRequiredError):
        await writes.handle_knowledge_upsert(_input(space.org, POLICY, TEXT))
    set_query_tag("")
    assert await reads.of(connected, f"{tag}-free") == {"suites": 1, "results": 0}
    assert await reads.of(connected, f"{tag}-covered") == {"suites": 2, "results": 1}

    # The added median: the same writes with the read answering "not covered",
    # interleaved.
    wired = suite_checks.for_documents

    async def not_covered(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    timed: dict[bool, list[float]] = {True: [], False: []}
    for n in range(80):
        real = n % 2 == 0
        monkeypatch.setattr(suite_checks, "for_documents", wired if real else not_covered)
        started = time.perf_counter()
        await writes.handle_knowledge_upsert(free(n))
        timed[real].append((time.perf_counter() - started) * 1000)
    monkeypatch.setattr(suite_checks, "for_documents", wired)
    with_read, without = statistics.median(timed[True]), statistics.median(timed[False])
    added = with_read - without
    print(
        f"knowledge.upsert p50 with the suite read {with_read:.1f} ms, without "
        f"{without:.1f} ms, added {added:.1f} ms"
    )
    assert added <= 20 * settings.latency_budget_multiplier, json.dumps(timed)
