"""`knowledge.source.exclude` against a real ClickHouse and a running server: the list
row the op writes is read back field by field, the excluded copy is retired when the op
answers, a later upload of the document stores nothing, a claimed turn names the
upstream ids of the list as it is then, a claim retires a copy that is live under a list
that names it, a row that does not decode starts no turn, and a caller without the role
is answered as for a source that does not exist."""

from __future__ import annotations

import json
from typing import Any

from server.knowledge.app.removal_audit import address_sha256
from tests.integration._eventually import wait_until
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    POLL,
    _assigned,
    _claimed,
    _post,
    _upload,
)

KEY = "knowledge_source_exclusions:notes"
TEXT = {
    "page-1": "# Slip rota\n\nThe brindlewick slipway is hosed down after the last boat.",
    "page-2": "# Fuel dock\n\nThe ostlereef fuel dock opens at first light on weekdays.",
}


def _row(ch: Any, org: str) -> tuple[str, str]:
    """The source's list row as stored: `(state_value, detail)`. `FINAL`: the newest
    version, whether or not the table's parts have merged."""
    ((value, detail),) = ch.query(
        "SELECT state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": HOME, "key": KEY},
    ).result_rows
    return str(value), str(detail)


def _write_row(ch: Any, org: str, source_id: str, detail: str) -> None:
    """The list row as another writer leaves it, with no op in between."""
    ch.insert(
        "loom.code_index_state",
        [[org, HOME, KEY, source_id, detail]],
        column_names=["org", "namespace", "state_key", "state_value", "detail"],
    )


def _live(ch: Any, org: str) -> set[str]:
    """The addresses of the namespace's live documents."""
    rows = ch.query(
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    return {str(row[0]) for row in rows}


def _put(base: str, worker: str, turn: dict[str, Any], org: str, document_id: str) -> Any:
    answer = _post(
        base,
        worker,
        "knowledge.source.worker.put",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "claim": turn["claim"],
            **_upload(document_id, TEXT[document_id]),
        },
    )
    assert answer.status_code == 200, answer.text[:300]
    return answer.json()


def _end(base: str, worker: str, turn: dict[str, Any], org: str) -> None:
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "claim": turn["claim"],
            "seq": 1,
            "done": True,
            "listing": "complete",
        },
    )
    assert done.status_code == 200, done.text[:300]


def _next_turn(base: str, host: str, worker: str, org: str) -> dict[str, Any]:
    """Ask for a sync, so the source is due at once, and claim its turn."""
    at = {"org": org, "namespace": HOME, "name": "notes"}
    asked = _post(base, host, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    return _claimed(base, worker, org)


def test_an_excluded_document_is_retired_and_not_stored_again(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the row the op writes differs in any field from what it was asked to
    keep, the copy is live when the op answers, a later upload of the document is
    stored, a claimed turn does not name the upstream id of each listed document and
    no other, a removed entry leaves no full sync request, a claim starts a turn over
    a live copy of a listed document, or a row that does not decode is read as empty."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "exclude")
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    op = "knowledge.source.exclude"

    turn = _claimed(base, worker, org)
    source_id = turn["source"]["source_id"]
    assert turn["source"]["excluded"] == []  # a source with no list
    first, second = (_put(base, worker, turn, org, one) for one in ("page-1", "page-2"))
    assert (first["status"], second["status"]) == ("stored", "stored")
    uri, kept = first["source_uri"], second["source_uri"]
    _end(base, worker, turn, org)
    assert _live(ch_client, org) == {uri, kept}

    excluded = _post(base, host, op, {**at, "add": [uri]})
    assert excluded.status_code == 200, excluded.text[:300]
    assert excluded.json() == {"name": "notes", "excluded": 1, "retired": [uri]}
    # The copy is gone when the op answers, and the other copy stays.
    assert _live(ch_client, org) == {kept}
    # The row: the source's own id, and the entry with every field.
    entry = {"source_uri": uri, "document_id": "page-1", "title": "Page page-1"}
    value, detail = _row(ch_client, org)
    assert value == source_id and json.loads(detail) == [entry]
    # Every reader of the namespace is shown the count and the entries.
    listed = _post(base, viewer, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert [s["excluded"] for s in listed.json()["sources"]] == [1]
    inspected = _post(base, viewer, "knowledge.source.inspect", at)
    assert inspected.status_code == 200 and inspected.json()["exclusions"] == [entry]

    # The op's audit row holds counts and the address's hash, never the address; the
    # retirement's names why.
    def both() -> list[Any] | None:
        rows = ch_client.query(
            "SELECT event_type, subject FROM loom.audit_log WHERE org = {org:String} "
            "AND event_type IN ('knowledge.source.exclude', 'knowledge.delete') ORDER BY ts",
            parameters={"org": org},
        ).result_rows
        return rows if len({row[0] for row in rows}) == 2 else None

    # The transport's row lands after the call answers.
    rows = wait_until(both, description="the exclusion's and the retirement's audit rows")
    audited = {str(row[0]): json.loads(row[1]) for row in rows}
    assert audited["knowledge.source.exclude"] == {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "add": 1,
        "remove": 0,
        "excluded": 1,
        "retired": 1,
        "address_sha256s": [address_sha256(uri)],
        "released_sha256s": [],
        "reason": "other",
    }
    assert audited["knowledge.delete"]["reason"] == "excluded"
    assert audited["knowledge.delete"]["address_sha256s"] == [address_sha256(uri)]
    assert uri not in " ".join(str(row[1]) for row in rows)

    # The next turn's upload of the document stores nothing, under a status a worker
    # that does not know the list already takes.
    turn = _next_turn(base, host, worker, org)
    # The turn is told the upstream's id of the listed document, never its address.
    assert turn["source"]["excluded"] == ["page-1"]
    again = _put(base, worker, turn, org, "page-1")
    assert (again["status"], again["source_uri"]) == ("unchanged", uri)
    assert _live(ch_client, org) == {kept}
    _end(base, worker, turn, org)

    # Removing the entry asks for a full turn, which stores the document again.
    back = _post(base, host, op, {**at, "remove": [uri]})
    assert back.status_code == 200 and back.json() == {
        "name": "notes",
        "excluded": 0,
        "retired": [],
    }
    assert _row(ch_client, org) == (source_id, "")
    turn = _claimed(base, worker, org)
    assert turn["source"]["full"] is True and turn["source"]["excluded"] == []
    assert _put(base, worker, turn, org, "page-1")["status"] == "stored"
    _end(base, worker, turn, org)
    assert _live(ch_client, org) == {uri, kept}

    # A copy that is live under a list that names it (written through a replica that
    # does not read the list): the next claim retires it before the turn starts.
    _write_row(ch_client, org, source_id, json.dumps([entry]))
    turn = _next_turn(base, host, worker, org)
    assert _live(ch_client, org) == {kept}
    assert turn["source"]["excluded"] == ["page-1"]
    _end(base, worker, turn, org)

    # A row that does not decode starts no turn and reads `blocked` to every reader.
    _write_row(ch_client, org, source_id, '{"entries": "not a list"}')
    asked = _post(base, host, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    refused = _post(base, worker, "knowledge.source.worker.claim", {"org": org, **POLL})
    assert refused.status_code == 200 and refused.json()["status"] == "none"
    assert refused.json()["attention"] == [
        {"namespace": HOME, "name": "notes", "status": "blocked", "reason": "exclusions_unreadable"}
    ]
    listed = _post(base, viewer, "knowledge.source.list", {"org": org, "namespace": HOME})
    (shown,) = listed.json()["sources"]
    assert (shown["sync"]["status"], shown["sync"]["reason"], shown["excluded"]) == (
        "blocked",
        "exclusions_unreadable",
        0,
    )
    # Writing the list again with the op clears it.
    rewritten = _post(base, host, op, {**at, "add": [kept]})
    assert rewritten.status_code == 200 and rewritten.json()["excluded"] == 1
    assert _claimed(base, worker, org)["source"]["name"] == "notes"
    assert _live(ch_client, org) == set()


def test_a_caller_without_the_role_is_refused_whether_or_not_the_source_exists(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a caller without the writer role on the source's namespace is not
    refused by the namespace gate (403), or is answered differently for a source that
    exists and one that does not, when a namespace administrator who did not assign the
    source changes its list, or when either call writes a row."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "exclude-role")
    turn = _claimed(base, worker, org)
    uri = _put(base, worker, turn, org, "page-1")["source_uri"]
    op = "knowledge.source.exclude"
    outsiders = [
        mint_test_token(org=org, namespaces=["team-other"], roles=["admin"], subject="omar"),
        mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera"),
    ]
    for token in outsiders:
        answers = []
        for name in ("notes", "no-such-source"):
            answer = _post(
                base, token, op, {"org": org, "namespace": HOME, "name": name, "add": [uri]}
            )
            detail = answer.json().get("detail")
            code = detail.get("code") if isinstance(detail, dict) else detail
            answers.append((answer.status_code, code))
        assert answers[0] == answers[1] and answers[0][0] == 403, answers
    # The gate a removal has: only the subject that assigned the source, or an operator.
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    managed = _post(base, admin, op, {"org": org, "namespace": HOME, "name": "notes", "add": [uri]})
    assert managed.status_code == 403, managed.text[:300]
    assert managed.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    # An address that is no copy of the source is refused by name, and nothing is kept.
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    stranger = f"source-doc:{turn['source']['source_id']}:" + "0" * 64
    wrong = _post(
        base, host, op, {"org": org, "namespace": HOME, "name": "notes", "add": [stranger]}
    )
    assert wrong.status_code == 422 and stranger[:40] in wrong.json()["detail"]["message"]
    rows = ch_client.query(
        "SELECT count() FROM loom.code_index_state FINAL WHERE org = {org:String} "
        "AND startsWith(state_key, 'knowledge_source_exclusions:')",
        parameters={"org": org},
    ).result_rows
    assert rows[0][0] == 0
    assert uri in _live(ch_client, org)
