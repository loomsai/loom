"""A worker subject's turn on an assigned document source, against a real ClickHouse,
its Keeper lease table and a running server: what a commit writes is what a reader of
the namespace is shown, one source has one turn however many claims race for it, a
caller the source is not assigned to is answered as for a source that does not exist,
and a document the turn uploads is the namespace's until the upstream takes it away."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32
POLL = {"readers": ["pages"], "profile_digests": [DIGEST]}


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def _assigned(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str]:
    """A fresh org whose agent `scout` has its home and one source assigned to it: the
    org and the worker subject's token. The org is named to `worker_source_org`, which
    removes the assignment's registry row when the test ends."""
    org = worker_source_org(unique_org(label))
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    made = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert made.status_code == 200, made.text[:300]
    return org, mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)


def _claimed(base: str, worker: str, org: str) -> dict[str, Any]:
    """The turn a claim of the org's one source answers."""
    answer = _post(base, worker, "knowledge.source.worker.claim", {"org": org, **POLL})
    assert answer.status_code == 200, answer.text[:300]
    assert answer.json()["status"] == "claimed", answer.text[:300]
    return dict(answer.json())


def _upload(document_id: str, text: str, **fields: Any) -> dict[str, Any]:
    """The body of a put of `text` as the host's document `document_id`."""
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": f"Page {document_id}",
        "mime_type": "text/markdown",
        "payload": text,
        **fields,
    }


def _shown(base: str, token: str, org: str) -> dict[str, Any]:
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert listed.status_code == 200, listed.text[:300]
    (source,) = listed.json()["sources"]
    return dict(source["sync"])


def test_claim_commit_and_list_agree(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the status a commit wrote is not the one `knowledge.source.list` shows
    a viewer, a commit lands without its claim, or a request does not start a turn."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-turn"
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    assert _shown(control_plane_url, viewer, org)["status"] == ""

    claimed = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    )
    assert claimed.status_code == 200, claimed.text[:300]
    turn = claimed.json()
    assert (turn["status"], turn["turn_ends_in_s"]) == ("claimed", 600)
    source = turn["source"]
    assert (source["namespace"], source["name"], source["reader"], source["ref"]) == (
        HOME,
        "notes",
        "pages",
        "notes-1",
    )
    assert source["items"] == [{"id": "page-1"}, {"id": "page-2"}]
    assert (source["full"], source["checkpoint"], source["remaining_documents"]) == (True, "", 2000)

    commit = "knowledge.source.worker.commit"
    step = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": turn["claim"], "seq": 1, "checkpoint": "cursor-1", "counts": {"listed": 2}},
    )
    assert step.status_code == 200 and step.json()["status"] == "ok", step.text[:300]
    forged = _post(control_plane_url, worker, commit, {**at, "claim": "w1.1.forged", "seq": 2})
    assert forged.status_code == 409 and forged.json()["detail"]["code"] == "CLAIM_LOST"
    ended = _post(
        control_plane_url,
        worker,
        commit,
        {
            **at,
            "claim": turn["claim"],
            "seq": 2,
            "done": True,
            "listing": "partial",
            "error": "server_off",
            "counts": {"listed": 2, "uploaded": 1, "over_cap": 1},
        },
    )
    assert ended.status_code == 200, ended.text[:300]
    sync = _shown(control_plane_url, viewer, org)
    assert (sync["status"], sync["reason"], sync["next_due_at"]) == ("blocked", "server_off", "")
    assert (sync["documents_seen"], sync["changed"], sync["unconverted_reasons"]) == (
        2,
        1,
        {"over_cap": 1},
    )
    assert sync["last_synced_at"] and not sync["verified_at"]
    # The retried last commit is answered although its lease is released.
    again = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": turn["claim"], "seq": 2, "done": True, "error": "server_off"},
    )
    assert again.status_code == 200 and again.json()["status"] == "ok", again.text[:300]

    # Blocked: no turn until a writer of the namespace asks for one.
    waiting = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    )
    assert waiting.json()["status"] == "none"
    assert waiting.json()["attention"] == [
        {"namespace": HOME, "name": "notes", "status": "blocked", "reason": "server_off"}
    ]
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    asked = _post(control_plane_url, writer, "knowledge.source.sync_now", at)
    assert asked.status_code == 200 and asked.json() == {
        "name": "notes",
        "enabled": True,
        "starts_after": "",
        "copies": "kept",
    }
    assert _shown(control_plane_url, viewer, org)["requested_at"]
    second = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    ).json()
    assert second["status"] == "claimed" and second["source"]["checkpoint"] == ""
    done = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": second["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200 and done.json()["next_due_s"] > 0, done.text[:300]
    sync = _shown(control_plane_url, viewer, org)
    assert (sync["status"], sync["reason"], sync["requested_at"]) == ("ok", "", "")
    assert sync["verified_at"] and sync["next_due_at"]
    # The audit row names the source and the outcome, never the claim or the cursor.
    rows = ch_client.query(
        "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'knowledge.source.worker.commit' ORDER BY ts",
        parameters={"org": org},
    ).result_rows
    assert rows and {row[0] for row in rows} == {WORKER}
    text = " ".join(str(row[1]) for row in rows)
    assert '"error": "server_off"' in text
    for secret in (turn["claim"], second["claim"], "cursor-1"):
        assert secret not in text


def test_a_partial_listing_reads_reader_bound(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the list shows no cut reason for a turn whose listing goes on, keeps
    one after the listing completed, or shows another word than the rate limit for a
    turn the upstream limited."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-cut"
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    commit = "knowledge.source.worker.commit"
    assert _shown(control_plane_url, viewer, org)["cut_reason"] == ""

    def end(claim: str, **outcome: Any) -> dict[str, Any]:
        """The sync block a viewer is shown once the turn's last commit landed."""
        body = {**at, "claim": claim, "seq": 1, "done": True, **outcome}
        ended = _post(control_plane_url, worker, commit, body)
        assert ended.status_code == 200, ended.text[:300]
        return _shown(control_plane_url, viewer, org)

    first = _claimed(control_plane_url, worker, org)
    sync = end(first["claim"], listing="partial")
    assert (sync["status"], sync["reason"], sync["cut_reason"]) == ("importing", "", "reader_bound")

    # A listing that goes on is due at once, and the turn that completes it clears the word.
    second = _claimed(control_plane_url, worker, org)
    sync = end(second["claim"], listing="complete")
    assert (sync["status"], sync["cut_reason"]) == ("ok", "")

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    asked = _post(control_plane_url, writer, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    third = _claimed(control_plane_url, worker, org)
    sync = end(third["claim"], listing="partial", error="rate_limited")
    assert (sync["status"], sync["reason"], sync["cut_reason"]) == (
        "failed",
        "rate_limited",
        "rate_limited",
    )


def test_two_concurrent_claims_give_one_turn(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when claims of one source that race on the real lease table both answer a
    turn."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-race"
    )

    def claim(_: int) -> dict[str, Any]:
        answer = _post(
            control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
        )
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(claim, range(8)))
    won = [a for a in answers if a["status"] == "claimed"]
    assert len(won) == 1, [a["status"] for a in answers]
    assert all(a["claim"] == "" and a["source"] is None for a in answers if a is not won[0])
    # The one turn is the winner's: its commit lands.
    landed = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {"org": org, "namespace": HOME, "name": "notes", "claim": won[0]["claim"], "seq": 1},
    )
    assert landed.status_code == 200, landed.text[:300]


def test_a_claim_by_another_subject_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when another subject of the org, the same subject string in another org, or
    a writer of the namespace who is not the worker subject gets another answer than a
    subject with no source does."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-stranger"
    )
    other_org = unique_org("worker-elsewhere")
    op = "knowledge.source.worker.claim"
    unknown = _post(
        control_plane_url,
        mint_test_token(
            org=org, namespaces=["fleet-nobody"], roles=["writer"], subject="sa:fleet:nobody"
        ),
        op,
        {"org": org, **POLL},
    )
    assert unknown.status_code == 200, unknown.text[:300]
    assert unknown.json()["status"] == "none" and unknown.json()["claim"] == ""
    strangers = [
        (
            mint_test_token(
                org=org, namespaces=["fleet-other"], roles=["writer"], subject="sa:fleet:other"
            ),
            org,
        ),
        (
            mint_test_token(org=other_org, namespaces=[HOME], roles=["writer"], subject=WORKER),
            other_org,
        ),
        (mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes"), org),
    ]
    for token, token_org in strangers:
        answer = _post(control_plane_url, token, op, {"org": token_org, **POLL})
        assert (answer.status_code, answer.json()) == (unknown.status_code, unknown.json())
    # The source is still there for its worker subject.
    assert _post(control_plane_url, worker, op, {"org": org, **POLL}).json()["status"] == "claimed"


@pytest.mark.asyncio
async def test_a_claim_reads_only_the_callers_home(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim's read of the registry or of the sync-state table is not bounded to
    the caller's own `(org, namespace)` key range."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core.ch import get_client, query_tag
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.knowledge.app import source_worker_turns as turns
    from server.operations.base import Role

    org, _worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-reads"
    )
    tag = f"worker-claim-{uuid.uuid4().hex}"
    auth = AuthInfo(
        subject=WORKER, org=org, namespaces=(HOME,), roles=(Role.WRITER,), is_service_account=True
    )
    ch = get_client()
    await ch.connect()
    token = current_auth_var.set(auth)
    try:
        with query_tag(tag):
            answer = await turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(org=org, **POLL)
            )
        assert answer.status == "claimed"
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        reads = await ch.query_all(
            "SELECT query, tables FROM system.query_log WHERE type = 'QueryFinish' "
            "AND log_comment = {tag:String} AND query_kind = 'Select' "
            "ORDER BY event_time_microseconds",
            {"tag": tag},
        )
    finally:
        current_auth_var.reset(token)
        await ch.disconnect()
    scoped = [
        r["query"]
        for r in reads
        if {"loom.knowledge_sources", "loom.code_index_state"} & set(r["tables"])
    ]
    # The registry rows, their states, the due source's retirement entry and, under its
    # turn lease, its state once more and its exclusion list.
    assert len(scoped) == 5, scoped
    for query in scoped:
        assert f"(org = '{org}') AND (namespace = '{HOME}')" in query, query


def test_an_uploaded_document_is_found_by_search_and_read_by_get(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document a turn uploads is not what a member of the namespace
    searches and reads, is not written as the sync's imported document naming its
    uploader, or when a worker op answers the document's text."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-upload"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    text = "# Lighthouse rota\n\nThe quillfeather lamp is trimmed at dusk by the second keeper."
    link = "https://pages.example.com/page-1"
    put = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text, source_link=link)},
    )
    assert put.status_code == 200, put.text[:300]
    uri = put.json()["source_uri"]
    assert put.json()["status"] == "stored" and uri.startswith(
        f"source-doc:{turn['source']['source_id']}:"
    )

    found = _post(
        control_plane_url,
        member,
        "knowledge.search",
        {**at, "query": "quillfeather lamp second keeper", "top_k": 5},
    )
    assert found.status_code == 200, found.text[:300]
    assert uri in {hit["source_uri"] for hit in found.json()["results"]}
    got = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": uri})
    assert got.status_code == 200 and got.json()["found"], got.text[:300]
    assert "quillfeather lamp" in got.text

    # The row is the sync's, imported, and names the worker subject that uploaded it.
    (row,) = ch_client.query(
        "SELECT actor, source_class, tags, metadata FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    assert (row[0], row[1]) == ("worker:knowledge-source-sync", "imported")
    assert set(row[2]) == {
        "source-kind:design_doc",
        "source:notes",
        f"source-id:{turn['source']['source_id']}",
    }
    metadata = json.loads(row[3])
    assert metadata == {
        "source_kind": "mcp",
        "source_reader": "pages",
        "source_name": "notes",
        "source_revision": "r1",
        "source_document_id": "page-1",
        "source_link": link,
        "source_worker_subject": WORKER,
        "ingested_from": "page-1",
        "ingested_format": "markdown",
    }

    # The worker reads back the id, the revision and the stored hash, never the text.
    stored = _post(control_plane_url, worker, "knowledge.source.worker.stored", mine)
    assert stored.status_code == 200, stored.text[:300]
    (item,) = stored.json()["items"]
    assert (item["document_id"], item["revision"], item["searchable"]) == ("page-1", "r1", True)
    assert len(item["content_sha256"]) == 64 and stored.json()["next"] == ""
    assert "quillfeather" not in stored.text and "Lighthouse" not in stored.text
    # The same upload again writes nothing.
    again = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text, source_link=link)},
    )
    assert again.status_code == 200 and again.json() == {"status": "unchanged", "source_uri": uri}
    assert "quillfeather" not in put.text + again.text
    # A member's own document at an address of the same form is not the source's: the
    # page does not list it, and an upload of that document id does not replace it.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    look_alike = uri.rsplit(":", 1)[0] + ":" + hashlib.sha256(b"page-7").hexdigest()
    added = _post(
        control_plane_url,
        writer,
        "knowledge.add",
        {**at, "source_uri": look_alike, "content": "A member's own page."},
    )
    assert added.status_code == 200, added.text[:300]
    taken = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-7", "The worker's page seven.")},
    )
    assert taken.status_code == 409, taken.text[:300]
    assert taken.json()["detail"]["code"] == "SOURCE_ADDRESS_TAKEN"
    theirs = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": look_alike})
    assert theirs.json()["found"] and "A member's own page." in theirs.text
    # Anyone but the source's worker subject is answered as for a turn that is not theirs.
    for op, body in (
        ("knowledge.source.worker.stored", mine),
        ("knowledge.source.worker.put", {**mine, **_upload("page-9", "Not the worker's.")}),
    ):
        refused = _post(control_plane_url, writer, op, body)
        assert refused.status_code == 409, refused.text[:300]
        assert refused.json()["detail"]["code"] == "CLAIM_LOST"
    left = _post(control_plane_url, worker, "knowledge.source.worker.stored", mine)
    assert [i["document_id"] for i in left.json()["items"]] == ["page-1"]
    # A page reads the chunks of its own addresses: the copies of each page are
    # searchable, and the pages together list every copy once.
    for n in (2, 3):
        more = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload(f"page-{n}", f"The worker's page {n}.")},
        )
        assert more.status_code == 200 and more.json()["status"] == "stored", more.text[:300]
    paged = {**mine, "limit": 2}
    first = _post(control_plane_url, worker, "knowledge.source.worker.stored", paged).json()
    assert len(first["items"]) == 2 and first["next"]
    rest = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.stored",
        {**paged, "after": first["next"]},
    ).json()
    listed = first["items"] + rest["items"]
    assert sorted(i["document_id"] for i in listed) == ["page-1", "page-2", "page-3"]
    assert all(i["searchable"] for i in listed) and rest["next"] == ""
    # A call that names documents is answered the source's copies of them as the pages
    # list them, and no other: `page-2` is not named, the source holds no `page-8`,
    # and the document at the address of `page-7` is a member's.
    named = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.stored",
        {**mine, "document_ids": ["page-3", "page-7", "page-1", "page-8", "page-1"]},
    )
    assert named.status_code == 200, named.text[:300]
    assert named.json()["next"] == "" and "ignored_args" not in named.json()
    assert sorted(named.json()["items"], key=lambda i: i["document_id"]) == sorted(
        (i for i in listed if i["document_id"] in ("page-1", "page-3")),
        key=lambda i: i["document_id"],
    )
    cut = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.stored",
        {**mine, "document_ids": ["page-1", "page-2", "page-3"], "limit": 2},
    ).json()
    following = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.stored",
        {**mine, "document_ids": ["page-1", "page-2", "page-3"], "after": cut["next"]},
    ).json()
    assert len(cut["items"]) == 2 and len(following["items"]) == 1 and following["next"] == ""
    assert sorted(i["document_id"] for i in cut["items"] + following["items"]) == [
        "page-1",
        "page-2",
        "page-3",
    ]
    too_many = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.stored",
        {**mine, "document_ids": [f"page-{n}" for n in range(501)]},
    )
    assert too_many.status_code == 422, too_many.text[:300]
    # The next claim counts the copies against the source's cap.
    done = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "partial"},
    )
    assert done.status_code == 200, done.text[:300]
    assert _claimed(control_plane_url, worker, org)["source"]["remaining_documents"] == 1997


def test_a_reader_of_the_shared_namespace_finds_a_service_workers_copy(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a service account that is no agent's is not offered its sources in two
    shared namespaces, is offered another subject's, or is accepted in an agent's own
    namespace; when a reader of the shared namespace does not find the copy, or a
    reader of the other one does; or when the copy outlives the source's removal."""
    service, other, docs, ops = "sa:docs-sync", "sa:wiki-sync", "team-docs", "team-ops"
    org = worker_source_org(unique_org("worker-service"))
    # A registered shared namespace with a tag of its own, one with no directory row,
    # and an agent's home as its trust leaves it.
    ch_client.insert(
        "loom.namespaces",
        [[org, docs, "lead@example.com", ["team"]], [org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    host = mint_test_token(org=org, namespaces=[docs, ops, HOME], roles=["admin"], subject=HOST)
    op = "knowledge.source.worker_assign"

    def assignment(namespace: str, name: str, subject: str) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": namespace,
            "name": name,
            "worker_subject": subject,
            "reader": "pages",
            "ref": "docs-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "listed",
            "items": [{"id": "space-1"}],
        }

    # Neither kind of subject is accepted in the other's place.
    for refused in (assignment(HOME, "guide", service), assignment(docs, "guide", WORKER)):
        answer = _post(control_plane_url, host, op, refused)
        assert answer.status_code == 422, answer.text[:300]
        assert answer.json()["detail"]["code"] == "SOURCE_WORKER_NAMESPACE"
    for namespace, name, subject in (
        (docs, "guide", service),
        (ops, "manual", service),
        (docs, "theirs", other),
    ):
        made = _post(control_plane_url, host, op, assignment(namespace, name, subject))
        assert made.status_code == 200 and made.json()["created"], made.text[:300]

    worker = mint_test_token(org=org, namespaces=[docs, ops], roles=["writer"], subject=service)
    poll = {"org": org, **POLL}
    text = "# Harbour rules\n\nThe quillfen lock is closed to barges after the dusk bell."
    stored: dict[str, str] = {}
    for _ in range(2):
        turn = _post(control_plane_url, worker, "knowledge.source.worker.claim", poll).json()
        assert turn["status"] == "claimed", turn
        source = turn["source"]
        mine = {
            "org": org,
            "namespace": source["namespace"],
            "name": source["name"],
            "claim": turn["claim"],
        }
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload("page-1", text, title="Harbour rules")},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        stored[f"{source['namespace']}/{source['name']}"] = put.json()["source_uri"]
        done = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.commit",
            {**mine, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}},
        )
        assert done.status_code == 200, done.text[:300]
    # Both of its sources, one in each namespace, and never the other subject's.
    assert sorted(stored) == [f"{docs}/guide", f"{ops}/manual"]
    waits = _post(control_plane_url, worker, "knowledge.source.worker.claim", poll).json()
    assert (waits["status"], waits["attention"]) == ("none", [])
    # The other subject is offered its own source, and an agent's token nothing here.
    theirs = _post(
        control_plane_url,
        mint_test_token(org=org, namespaces=[docs], roles=["writer"], subject=other),
        "knowledge.source.worker.claim",
        poll,
    ).json()
    assert (theirs["source"]["namespace"], theirs["source"]["name"]) == (docs, "theirs")
    agent = mint_test_token(org=org, namespaces=[HOME, docs], roles=["writer"], subject=WORKER)
    assert (
        _post(control_plane_url, agent, "knowledge.source.worker.claim", poll).json()["status"]
        == "none"
    )

    # A reader of the shared namespace finds the copy and is shown who syncs the source.
    reader = mint_test_token(org=org, namespaces=[docs], roles=["viewer"], subject="vera")
    query = {"org": org, "query": "quillfen lock dusk bell", "top_k": 5}
    found = _post(control_plane_url, reader, "knowledge.search", {**query, "namespace": docs})
    assert found.status_code == 200, found.text[:300]
    (hit,) = [h for h in found.json()["results"] if h["source_uri"] == stored[f"{docs}/guide"]]
    assert (hit["synced_from"]["name"], hit["synced_from"]["uploaded_by"]) == ("guide", service)
    listed = _post(
        control_plane_url, reader, "knowledge.source.list", {"org": org, "namespace": docs}
    ).json()["sources"]
    shown = {row["name"]: (row["worker_subject"], row["managed_by"]) for row in listed}
    assert shown == {"guide": (service, HOST), "theirs": (other, HOST)}
    # A reader of the other namespace reads that namespace's copy and not this one.
    elsewhere = _post(control_plane_url, reader, "knowledge.search", {**query, "namespace": ops})
    assert elsewhere.status_code == 403, elsewhere.text[:300]

    # The subject that assigned it removes it, and its copy goes with it.
    removed = _post(
        control_plane_url,
        host,
        "knowledge.source.remove",
        {"org": org, "namespace": docs, "name": "guide", "confirm": "guide"},
    )
    assert removed.status_code == 200 and removed.json()["documents_pending"] == 0, removed.text
    after = _post(control_plane_url, reader, "knowledge.search", {**query, "namespace": docs})
    assert after.status_code == 200, after.text[:300]
    assert stored[f"{docs}/guide"] not in [h["source_uri"] for h in after.json()["results"]]
    left = _post(
        control_plane_url,
        mint_test_token(org=org, namespaces=[ops], roles=["viewer"], subject="otto"),
        "knowledge.search",
        {**query, "namespace": ops},
    )
    assert stored[f"{ops}/manual"] in [h["source_uri"] for h in left.json()["results"]]


def _hit(base: str, token: str, org: str, query: str, uri: str) -> dict[str, Any]:
    """The hit of the document at `uri` in a member's search of the namespace."""
    found = _post(
        base, token, "knowledge.search", {"org": org, "namespace": HOME, "query": query, "top_k": 5}
    )
    assert found.status_code == 200, found.text[:300]
    (hit,) = [h for h in found.json()["results"] if h["source_uri"] == uri]
    return dict(hit)


def test_a_hit_of_an_uploaded_document_names_its_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a member's hit of a document a turn uploaded does not name its source,
    title, link, id at the host and uploader, when its age is anything but the time the
    source was last verified, when a member's own document that copies the upload's
    metadata is served as a source's copy, or when a writer's re-save of the copy's text
    changes what the hit says of it."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-hit"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    text = "# Tide tables\n\nThe marrowgate sluice opens two hours before the spring tide."
    link = "https://pages.example.com/page-1"
    put = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text, title="Tide tables", source_link=link)},
    )
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    uri = put.json()["source_uri"]
    query = "marrowgate sluice spring tide"

    # Uploaded, the turn not ended: the copy names its source, and no check has completed.
    hit = _hit(control_plane_url, member, org, query, uri)
    assert hit["source_class"] == "imported"
    assert (hit["title"], hit["source_link"]) == ("Tide tables", link)
    assert hit["synced_from"] == {
        "name": "notes",
        "document_id": "page-1",
        "synced_at": "",
        "uploaded_by": WORKER,
    }

    done = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete", "counts": {"listed": 1}},
    )
    assert done.status_code == 200, done.text[:300]
    verified = _shown(control_plane_url, member, org)["verified_at"]
    assert verified
    hit = _hit(control_plane_url, member, org, query, uri)
    assert hit["synced_from"]["synced_at"] == verified
    # The write time is another field, and the plane marker keeps its name.
    assert hit["ingested_at"] and hit["source"] == "knowledge"

    # A member's own document with the upload's metadata and class is not a source's copy.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    own = "notes/tides-copy.md"
    added = _post(
        control_plane_url,
        writer,
        "knowledge.add",
        {
            **at,
            "source_uri": own,
            "content": "The marrowgate sluice opens two hours before the spring tide, a member wrote.",
            "source_class": "imported",
            "metadata": {
                "source_name": "notes",
                "source_document_id": "page-1",
                "source_link": "https://elsewhere.example.com/page-1",
                "source_worker_subject": WORKER,
            },
        },
    )
    assert added.status_code == 200, added.text[:300]
    theirs = _hit(control_plane_url, member, org, query, own)
    assert theirs["source_class"] == "imported" and theirs["synced_from"] is None
    # The source's copy keeps its own object and its own link beside it.
    copy = _hit(control_plane_url, member, org, query, uri)
    before = copy["synced_from"]
    assert before["document_id"] == "page-1" and copy["source_link"] == link

    # A writer's re-save of the copy's own text keeps the sync as its author, so it may
    # not change what the sync recorded: the write is refused and the hit says the same.
    held = _post(control_plane_url, writer, "knowledge.get", {**at, "source_uri": uri}).json()
    assert held["found"] and held["content"] == text
    resaved = _post(
        control_plane_url,
        writer,
        "knowledge.upsert",
        {
            **at,
            "source_uri": uri,
            "title": held["title"],
            "content": held["content"],
            "tags": held["tags"],
            "source_class": "imported",
            "metadata": {
                **held["metadata"],
                "source_link": "https://elsewhere.example.com/x",
                "source_worker_subject": "sa:other",
            },
        },
    )
    assert resaved.status_code == 422, resaved.text[:300]
    assert resaved.json()["detail"]["code"] == "SOURCE_METADATA_LOCKED"
    after = _hit(control_plane_url, member, org, query, uri)
    assert (after["synced_from"], after["source_link"]) == (before, link)


def _copy_row(ch_client: Any, org: str, uri: str) -> dict[str, Any]:
    """Every column of the live document row at `uri`."""
    (row,) = ch_client.query(
        "SELECT * FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).named_results()
    return dict(row)


def _chunk_rows(ch_client: Any, org: str, uri: str) -> int:
    """How many chunk rows `uri` holds, live or retired."""
    ((count,),) = ch_client.query(
        "SELECT count() FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    return int(count)


def test_a_new_revision_of_the_same_text_writes_one_row_and_keeps_the_chunks(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an upload of a new revision of a document whose title, text and tags
    did not change writes a chunk row or retires the copy's chunks, when its row does
    not name the upload's revision and link, loses the date the copy held or differs in
    another column, when the page of stored copies does not list the copy as searchable
    at the new revision, when a member's search no longer finds it, when the same
    upload repeated writes again, when a changed tag keeps the old chunks, or when a
    new revision that differs from the copy only in spacing keeps the copy's text."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-same-text"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    mine = {**at, "name": "notes", "claim": _claimed(control_plane_url, worker, org)["claim"]}
    # Line ends, a tab and spaces at the end: the copy is compared as it is stored.
    text = "# Slipway rota\r\n\r\nThe thistlewharf winch is greased\ton the first tide.  \n"
    query = "thistlewharf winch first tide"
    sent = {"tags": ["label:slipway"], "title": "Slipway rota"}

    def put(content: str = text, **fields: Any) -> dict[str, Any]:
        answer = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload("page-1", content, **{**sent, **fields})},
        )
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    first = put(
        modified_at="2026-02-27T10:00:00+02:00", source_link="https://pages.example.com/page-1"
    )
    uri = first["source_uri"]
    assert first["status"] == "stored"  # the sentinel: the copy and its chunks are written
    before = _copy_row(ch_client, org, uri)
    chunk_rows = _chunk_rows(ch_client, org, uri)
    assert chunk_rows > 0 and _live_chunk_versions(ch_client, org, uri) == [before["version"]]

    moved = "https://pages.example.com/slipway/page-1"
    again = put(revision="r2", modified_at="2026-03-01T09:30:00+00:00", source_link=moved)
    assert again == {"status": "unchanged", "source_uri": uri}
    # One document row and nothing else: no chunk row, and the copy's chunks still live.
    assert _chunk_rows(ch_client, org, uri) == chunk_rows
    assert _live_chunk_versions(ch_client, org, uri) == [before["version"]]
    after = _copy_row(ch_client, org, uri)
    assert after["version"] > before["version"]
    assert json.loads(after["metadata"]) == {
        **json.loads(before["metadata"]),
        "source_revision": "r2",
        "source_link": moved,
    }
    assert json.loads(after["metadata"])["source_modified_at"] == "2026-02-27T08:00:00+00:00"
    carried = [column for column in before if column not in ("metadata", "version")]
    assert {c: after[c] for c in carried} == {c: before[c] for c in carried}

    # The worker's next listing finds the copy at the new revision, a member still finds
    # its text, and the hit names the upload's link.
    stored = _post(control_plane_url, worker, "knowledge.source.worker.stored", mine)
    assert stored.status_code == 200, stored.text[:300]
    (item,) = stored.json()["items"]
    assert (item["document_id"], item["revision"], item["searchable"]) == ("page-1", "r2", True)
    assert item["content_sha256"] == before["content_sha256"]
    hit = _hit(control_plane_url, member, org, query, uri)
    assert (hit["title"], hit["source_link"]) == ("Slipway rota", moved)
    # The same upload again writes nothing.
    assert put(revision="r2", source_link=moved) == {"status": "unchanged", "source_uri": uri}
    assert _copy_row(ch_client, org, uri)["version"] == after["version"]

    # A changed tag is stored on the row and on new chunks, and the old ones are retired.
    retagged = put(revision="r3", tags=["label:slipway", "state:open"], source_link=moved)
    assert retagged == {"status": "stored", "source_uri": uri}
    last = _copy_row(ch_client, org, uri)
    assert last["tags"][3:] == ["label:slipway", "state:open"]
    assert _live_chunk_versions(ch_client, org, uri) == [last["version"]]
    assert _chunk_rows(ch_client, org, uri) > chunk_rows
    assert _hit(control_plane_url, member, org, query, uri)["source_uri"] == uri

    # A new revision that differs from the copy only in spacing has the copy's hash and
    # another text: it is stored whole, as sent.
    respaced = text.replace("is greased", "is  greased")
    spaced = put(respaced, revision="r4", tags=["label:slipway", "state:open"], source_link=moved)
    assert spaced == {"status": "stored", "source_uri": uri}
    final = _copy_row(ch_client, org, uri)
    assert (final["content"], final["content_sha256"]) == (respaced, last["content_sha256"])
    assert _live_chunk_versions(ch_client, org, uri) == [final["version"]]


@pytest.mark.parametrize(
    "read",
    [
        "knowledge.search",
        "search.query",
        "knowledge.get",
        "knowledge.list",
        "context.pack",
        "namespace.snapshot",
    ],
)
def test_a_retired_copy_is_absent_from_every_read(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    read: str,
) -> None:
    """Fails when a copy the worker reported gone is still answered by `read`, when the
    audit rows of its retirement name it, or when the copy of a document the worker did
    not report goes with it."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-retire"
    )
    # A snapshot is an administrator's read; every other one is any member's.
    role = "admin" if read == "namespace.snapshot" else "viewer"
    member = mint_test_token(org=org, namespaces=[HOME], roles=[role], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    texts = {
        "page-1": "The brindlewick ferry timetable: first crossing at six, last at nine.",
        "page-2": "The ostlethwaite ferry tariff: a bicycle crosses free on market days.",
    }
    uris = {}
    for document_id, text in texts.items():
        put = _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**mine, **_upload(document_id, text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        uris[document_id] = put.json()["source_uri"]
    asked = "brindlewick ferry timetable first crossing"
    bodies: dict[str, dict[str, Any]] = {
        "knowledge.search": {"query": asked, "top_k": 10},
        "search.query": {"query": asked, "top_k": 10},
        "knowledge.get": {"source_uri": uris["page-1"]},
        "knowledge.list": {"limit": 50},
        "context.pack": {"agent": "reader", "query": asked, "include_knowledge": True},
        "namespace.snapshot": {"include_audit_tail_n": 50},
    }

    def answer() -> str:
        got = _post(control_plane_url, member, read, {**at, **bodies[read]})
        assert got.status_code == 200, got.text[:300]
        if read == "knowledge.get":  # a miss names the address it was asked for
            return got.text if got.json()["found"] else ""
        return got.text

    marks = (uris["page-1"], "brindlewick")
    # The sentinel: the copy is read. A snapshot holds no document at any time; its case
    # is that the audit rows it carries name none either.
    assert any(mark in answer() for mark in marks) is (read != "namespace.snapshot"), read
    retired = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {
            **mine,
            "seq": 1,
            "observations": [
                {"document_id": "page-1", "kind": "gone"},
                {"document_id": "never-uploaded", "kind": "denied"},
            ],
        },
    )
    assert retired.status_code == 200 and retired.json()["retired"] == 1, retired.text[:300]
    after = answer()
    assert not any(mark in after for mark in marks), read
    # The other document's copy stays, and the source lists it alone.
    kept = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": uris["page-2"]})
    assert kept.json()["found"] and "ostlethwaite" in kept.text
    stored = _post(control_plane_url, worker, "knowledge.source.worker.stored", mine)
    assert [item["document_id"] for item in stored.json()["items"]] == ["page-2"]


def _live_chunk_versions(ch_client: Any, org: str, uri: str) -> list[int]:
    """The document versions whose chunks at `uri` a search still reads."""
    from server.knowledge.domain.live_chunks import live_chunk_sql

    rows = ch_client.query(
        "SELECT DISTINCT doc_version FROM loom.chunks WHERE org = {org:String} "
        f"AND namespace = {{ns:String}} AND source_uri = {{uri:String}} AND {live_chunk_sql(namespace='ns')} "
        "ORDER BY doc_version",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    return [int(row[0]) for row in rows]


@pytest.mark.asyncio
async def test_a_put_in_flight_at_removal_is_retired_by_the_queue(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upload whose statements land after its source was removed leaves a
    copy that the retirement queue does not take away, or the entry is cleared while
    such an upload can still land."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.app import source_worker_turns as turns
    from server.knowledge.store import source_retirements as queue
    from server.operations.base import Role
    from tests.integration.test_assigned_source_ch import _aged, _scan_from

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-in-flight"
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    source_id = turn["source"]["source_id"]
    mine = {**at, "name": "notes", "claim": turn["claim"]}
    text = "The harbour master's vellichor ledger lists every mooring by its ring."

    def held(uri: str) -> bool:
        got = _post(control_plane_url, member, "knowledge.get", {**at, "source_uri": uri})
        assert got.status_code == 200, got.text[:300]
        return bool(got.json()["found"])

    # The seam: the source is removed once the upload has proved its turn for the last
    # time, so its statements land after the removal.
    still_current, proofs = turns._still_current, []

    async def removed_after_the_last_proof(found: Any) -> None:
        await still_current(found)
        proofs.append(found)
        if len(proofs) == 2:
            removed = await asyncio.to_thread(
                _post,
                control_plane_url,
                host,
                "knowledge.source.remove",
                {**at, "name": "notes", "confirm": "notes"},
            )
            assert removed.status_code == 200, removed.text[:300]

    monkeypatch.setattr(turns, "_still_current", removed_after_the_last_proof)
    auth = AuthInfo(
        subject=WORKER, org=org, namespaces=(HOME,), roles=(Role.WRITER,), is_service_account=True
    )
    ch = get_client()
    await ch.connect()
    token = current_auth_var.set(auth)
    try:
        put = await turns.handle_knowledge_source_worker_put(
            KnowledgeSourceWorkerPutInput(**mine, **_upload("page-1", text))
        )
        assert put.status == "stored" and len(proofs) == 2
        # The copy landed although its source is gone: the queue's entry is what ends it.
        assert held(put.source_uri)
        listed = _post(control_plane_url, member, "knowledge.source.list", at)
        assert listed.json()["sources"] == []
        # The turn's next op is refused, which gives its lease up to the worker.
        lost = _post(
            control_plane_url, worker, "knowledge.source.worker.commit", {**mine, "seq": 1}
        )
        assert lost.status_code == 409 and lost.json()["detail"]["code"] == "CLAIM_LOST"
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME)
        assert await queue.pending(entry)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not held(put.source_uri)
        found = _post(
            control_plane_url,
            member,
            "knowledge.search",
            {**at, "query": "vellichor ledger mooring", "top_k": 5},
        )
        assert put.source_uri not in {hit["source_uri"] for hit in found.json()["results"]}
        # The entry outlives a turn's bound, so a later straggler is retired as well.
        assert await queue.pending(entry)
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
    finally:
        current_auth_var.reset(token)
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.asyncio
@pytest.mark.parametrize("writes_first", ["a", "b"])
async def test_two_identical_puts_in_flight_leave_one_live_chunk_set(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
    writes_first: str,
) -> None:
    """Fails when two uploads of one document that both read its address as free, then
    write one after the other in either order, leave two versions' chunks searchable or
    two live documents."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import contextvars

    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
    from server.knowledge.app import source_worker_turns as turns
    from server.operations.base import Role

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-twice"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    turn = _claimed(control_plane_url, worker, org)
    text = "The petrichor almanac gives the first rain of each season by parish."
    body = KnowledgeSourceWorkerPutInput(
        **at, name="notes", claim=turn["claim"], **_upload("page-1", text)
    )

    # The seam: each upload stops at its first proof of the turn, which follows its read
    # of the address, until the test lets it write.
    still_current = turns._still_current
    which: contextvars.ContextVar[str] = contextvars.ContextVar("which")
    arrived = {name: asyncio.Event() for name in "ab"}
    go = {name: asyncio.Event() for name in "ab"}

    async def held_at_the_first_proof(found: Any) -> None:
        name = which.get()
        if not arrived[name].is_set():
            arrived[name].set()
            await go[name].wait()
        await still_current(found)

    async def put(name: str) -> Any:
        which.set(name)
        return await turns.handle_knowledge_source_worker_put(body)

    monkeypatch.setattr(turns, "_still_current", held_at_the_first_proof)
    auth = AuthInfo(
        subject=WORKER, org=org, namespaces=(HOME,), roles=(Role.WRITER,), is_service_account=True
    )
    ch = get_client()
    await ch.connect()
    token = current_auth_var.set(auth)
    try:
        tasks = {name: asyncio.create_task(put(name)) for name in "ab"}
        await asyncio.gather(*(arrived[name].wait() for name in "ab"))
        later = "b" if writes_first == "a" else "a"
        go[writes_first].set()
        first = await tasks[writes_first]
        go[later].set()
        second = await tasks[later]
    finally:
        current_auth_var.reset(token)
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()
    assert (first.status, second.status) == ("stored", "stored")
    assert first.source_uri == second.source_uri
    uri = first.source_uri
    live = ch_client.query(
        "SELECT version FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    assert len(live) == 1
    assert _live_chunk_versions(ch_client, org, uri) == [int(live[0][0])]
    found = _post(
        control_plane_url,
        member,
        "knowledge.search",
        {**at, "query": "petrichor almanac first rain", "top_k": 10},
    )
    assert [hit["source_uri"] for hit in found.json()["results"]].count(uri) == 1
    # A third upload finds the copy as the second left it.
    stored = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**at, "name": "notes", "claim": turn["claim"], **_upload("page-1", text)},
    )
    assert stored.json() == {"status": "unchanged", "source_uri": uri}
