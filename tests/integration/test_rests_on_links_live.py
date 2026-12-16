"""`decisions:` links written on a live server whose decision links gate is open (a fleet
of one, at migration 255 or later): a missing key and an unreadable one warn alike, a
bare key's warning names where it is, a `memory:` key links at the decision's version, a
repository's document links only its own namespace and shows its warnings in the list
and the Rests on list, a revision keeps the edges it still names and warns about a
decision that left, a document written while the gate was closed links in the reconcile
pass after it opens while its org rests, and the `decisions` argument merges into the
text with its comments kept.

A defect these fail on: an unreadable key told apart from a missing one (it would confirm
the key exists), a bare key's warning that does not say where the key is, a `memory:` key
that does not link, a repository's document that links another namespace's decision or
hides its warnings, a revision that ends an edge its text still names, warns without the
change to a writer who reads it or with it to one who does not, or does not link the key
named in its place, a closed gate that links or a resting org whose records wait for its
next cycle once it opens, and an argument that drops the text's comments.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import contextlib
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.code.domain.index.repo_documents import KIND_TAG, address  # noqa: E402
from server.core.datetimes import naive_utc_now  # noqa: E402
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput  # noqa: E402
from server.knowledge.app import anchor_reconcile, decision_gate, writes  # noqa: E402
from server.knowledge.app.anchor_pass import AnchorPassResult  # noqa: E402
from server.knowledge.domain import anchor_grammar as grammar  # noqa: E402
from server.knowledge.domain.mark_notes import TEMPLATES  # noqa: E402
from server.knowledge.domain.marks import iso  # noqa: E402
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR  # noqa: E402
from server.knowledge.store import document_parses  # noqa: E402
from server.memory.app import decision_targets  # noqa: E402
from server.observability import invocation  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_decision_marks_read_live_ch import (  # noqa: E402
    _identity,
    _live_edges,
    _mark,
    _part,
    _seed,
)

S, T = "kb/retries.md", "kb/billing.md"
S_TEXT = "# Retries\n\nA failed upload part is retried three times.\n"
T_TEXT = "# Billing\n\nInvoices go out on the first of the month.\n"


class _Loom:
    """One org with a namespace of documents, one of decisions the writer reads and one
    it does not; written as a person who reads the first two."""

    def __init__(self, url: str, mint: Callable[..., str]) -> None:
        tag = uuid.uuid4().hex[:6]
        self.url, self.mint, self.org = url, mint, unique_org("rests-on-links")
        self.ns, self.dns, self.secret = f"rl-{tag}", f"rl-shop-{tag}", f"rl-secret-{tag}"
        self.token = self.token_for(self.ns, self.dns)

    def token_for(self, *namespaces: str) -> str:
        return self.mint(
            org=self.org,
            namespaces=list(namespaces),
            roles=["writer"],
            subject="ada@example.com",
            is_service_account=False,
        )

    def post(
        self, op: str, body: dict[str, Any], *, token: str = "", status: int = 200
    ) -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, "namespace": self.ns, **body},
            headers={"Authorization": f"Bearer {token or self.token}"},
            timeout=120,
        )
        assert r.status_code == status, f"{op}: {r.status_code} {r.text}"
        return r.json()

    def write(self, uri: str, text: str, *, token: str = "", **body: Any) -> dict[str, Any]:
        return self.post(
            "knowledge.upsert", {"source_uri": uri, "content": text, **body}, token=token
        )

    def decide(self, namespace: str, scenario: str, *, token: str = "") -> str:
        """Records a decision in `namespace`; its key."""
        body = {
            "namespace": namespace,
            "agent": "ada",
            "category": "retries",
            "scenario": scenario,
            "reasoning": "Measured on the upload path.",
            "outcome": "Retry each part three times.",
        }
        return str(self.post("decision.record", body, token=token)["memory_key"])

    def address(self, key: str) -> str:
        return f"{self.dns}/{key}"


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Loom:
    return _Loom(control_plane_url, mint_test_token)


def _named(keys: list[str], body: str = S_TEXT) -> str:
    return "---\ndecisions:\n" + "".join(f"  - {k}\n" for k in keys) + "---\n" + body


def _absent() -> str:
    return "decision:" + uuid.uuid4().hex[:16]


def _edges(ch: Any, loom: _Loom, uri: str) -> list[tuple[Any, ...]]:
    """(target_namespace, target_uri, target_revision, target_revision_now) of each live
    rests_on edge of the document, as its newest version."""
    return sorted(
        ch.query(
            "SELECT target_namespace, target_uri, target_revision, target_revision_now"
            " FROM loom.document_links FINAL WHERE org = {o:String} AND namespace = {n:String}"
            " AND source_uri = {u:String} AND kind = 'rests_on' AND tombstoned_at IS NULL",
            parameters={"o": loom.org, "n": loom.ns, "u": uri},
        ).result_rows
    )


def _ordinal(loom: _Loom, namespace: str, key: str) -> int:
    states = run(lambda: decision_targets.key_states(loom.org, namespace, [key]))
    return int(states[key].ordinal)


def test_unknown_and_unreadable_keys_warn_alike(loom: _Loom, ch_client: Any) -> None:
    """AC10: a key the writer cannot read is worded as one Loom cannot find."""
    held = loom.decide(loom.secret, "Retry delay", token=loom.token_for(loom.secret))
    keys = [f"{loom.secret}/{_absent()}", f"{loom.secret}/{held}"]
    out = loom.write(S, _named(keys))
    warned = out["decision_warnings"]
    assert [(w["code"], w["key"]) for w in warned] == [("unknown", k) for k in keys]
    assert warned[0]["message"].replace(keys[0], "<key>") == warned[1]["message"].replace(
        keys[1], "<key>"
    )
    assert _edges(ch_client, loom, S) == []


def test_bare_key_hint_names_the_namespace(loom: _Loom) -> None:
    """AC10: a bare key names a decision of the document's namespace; its warning names
    the namespace the writer reads that holds it."""
    key = loom.decide(loom.dns, "Backoff for part retries")
    (warned,) = loom.write(S, _named([key]))["decision_warnings"]
    assert warned["code"] == "unknown"
    assert warned["message"].endswith(f" Write {loom.dns}/{key}.")


def test_memory_prefixed_key_links(loom: _Loom, ch_client: Any) -> None:
    """AC11: the edge records the decision's version as it was named."""
    key = loom.decide(loom.dns, "Backoff for part retries")
    out = loom.write(S, _named([f"memory:{loom.dns}/{key}  # backoff"]))
    assert out["decision_warnings"] == []
    n = _ordinal(loom, loom.dns, key)
    assert _edges(ch_client, loom, S) == [(loom.dns, key, n, n)]
    got = loom.post("knowledge.get", {"source_uri": S})
    assert [(e["state"], e["key"]) for e in got["rests_on"]] == [("current", key)]


async def _as_mirror(loom: _Loom, uri: str, rid: str, text: str) -> None:
    """Writes a repository's document as the repository mirror does: its actor, no end
    user and no transport."""
    from server.auth.context import current_auth_var
    from server.memory.domain.provenance import pipeline_actor

    bound = current_auth_var.set(None)
    try:
        with pipeline_actor(REPO_DOCUMENTS_ACTOR):
            await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=loom.org,
                    namespace=loom.ns,
                    source_uri=uri,
                    content=text,
                    tags=[KIND_TAG, f"repo:{rid}"],
                ),
                duplicate_hints=False,
                review_route="internal:repo-documents",
            )
    finally:
        current_auth_var.reset(bound)


def test_repository_spec_unknown_key_shows_in_list_and_rests_on(
    loom: _Loom, ch_client: Any
) -> None:
    """AC10: a repository's document names an unknown key of its namespace and a live one
    of another: neither links, the list counts both and the Rests on list says why."""
    rid = uuid.uuid4().hex[:10]
    uri = address(rid, "docs/spec.md")
    elsewhere = loom.decide(loom.dns, "Backoff for part retries")
    run(lambda: _as_mirror(loom, uri, rid, _named([_absent(), loom.address(elsewhere)])))
    rows = loom.post("knowledge.list", {"limit": 50})["rows"]
    assert [r["decision_warnings"] for r in rows if r["source_uri"] == uri] == [2]
    got = loom.post("knowledge.get", {"source_uri": uri})
    assert [(e["state"], e["reason"]) for e in got["rests_on"]] == [
        ("not_linked", "unknown"),
        ("not_linked", "own_namespace_only"),
    ]
    assert _edges(ch_client, loom, uri) == []


def test_revision_rules(loom: _Loom, ch_client: Any) -> None:
    """AC5: D links on S and T, is withdrawn, and an open part names it on both. A
    revision still naming D keeps the edge and the part and warns, with the change to a
    writer who reads D and without it to one who does not; one naming D2 in its place
    links D2 at its version, ends D's edge and closes the part. On T, once confirmed, a
    revision still naming D keeps the edge and warns of nothing."""
    d = loom.decide(loom.dns, "Retry delay for failed parts")
    d2 = loom.decide(loom.dns, "Backoff for part retries")
    a, a2 = loom.address(d), loom.address(d2)
    loom.write(S, _named([a]))
    loom.write(T, _named([a], T_TEXT))
    linked = _ordinal(loom, loom.dns, d)
    assert (
        _edges(ch_client, loom, S) == _edges(ch_client, loom, T) == [(loom.dns, d, linked, linked)]
    )
    loom.post("memory.delete", {"namespace": loom.dns, "agent": "ada", "memory_key": d})
    now = _ordinal(loom, loom.dns, d)
    part = replace(
        _part(loom, d),
        state="deleted",
        change_kind="retired",
        revision_used=linked,
        revision_now=now,
    )
    ids = {uri: _identity(ch_client, loom, uri) for uri in (S, T)}
    marked = [(uri, _mark(loom, uri, "decision", part)) for uri in (S, T)]
    run(lambda: _seed(loom, ids, *marked))

    out = loom.write(S, _named([a], S_TEXT + "\nRevised.\n"))
    (warned,) = out["decision_warnings"]
    assert (warned["code"], warned["key"]) == ("still_names_changed", a)
    assert "it was withdrawn" in warned["message"]
    assert warned["message"].endswith(TEMPLATES["decision_warning.argument_adds"])
    assert out["marks_cleared"] == [] and len(_live_edges(ch_client, loom, S)) == 1

    out = loom.write(S, _named([a], S_TEXT + "\nRevised again.\n"), token=loom.token_for(loom.ns))
    (warned,) = out["decision_warnings"]
    unreadable = TEMPLATES["decision_warning.still_names.unreadable"].format(declared=a)
    assert warned["message"] == unreadable + TEMPLATES["decision_warning.argument_adds"]
    assert out["marks_cleared"] == [] and len(_live_edges(ch_client, loom, S)) == 1

    out = loom.write(S, _named([a2]))
    assert out["decision_warnings"] == []
    assert [m["cause"] for m in out["marks_cleared"]] == ["decision"]
    n2 = _ordinal(loom, loom.dns, d2)
    assert _edges(ch_client, loom, S) == [(loom.dns, d2, n2, n2)]
    (doc,) = loom.post("knowledge.inspect", {"source_uri": S})["listed"]
    assert [e["closed"]["how"] for e in doc["stale_history"]] == ["decision_dropped"]

    seen = {"namespace": loom.dns, "key": d, "version": now}
    confirm = [{"section": "", "seen_decision": seen}]
    loom.post("knowledge.update_metadata", {"source_uri": T, "confirm": confirm, "note": "holds"})
    out = loom.write(T, _named([a], T_TEXT + "\nRevised.\n"))
    assert out["decision_warnings"] == [] and out["marks_open"] == []
    assert len(_live_edges(ch_client, loom, T)) == 1
    assert [e["state"] for e in loom.post("knowledge.get", {"source_uri": T})["rests_on"]] == [
        "kept"
    ]


@contextlib.contextmanager
def _over_http(loom: _Loom, *namespaces: str) -> Iterator[None]:
    """In-process calls in this block run as a person's HTTP request on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="ada@example.com",
            org=loom.org,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        with invocation.bind({"transport": "http"}):
            yield
    finally:
        set_current_auth(before)


def test_gate_closed_then_open(
    loom: _Loom, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write while the gate is closed stores version 6 and `not_linked_yet`. Its org's
    cycle ends and rests, with the probe's watermark past the write; the first pass that
    reads the gate open links the document, while the org still rests."""
    from server.core import org_registry
    from server.settings import settings

    key = loom.decide(loom.ns, "Retry delay for failed parts")
    gate = {"open": False}

    async def links_open() -> bool:
        return gate["open"]

    async def orgs() -> list[str]:
        return [loom.org]

    async def refused() -> list[str]:
        return []

    monkeypatch.setattr(decision_gate, "links_open", links_open)
    monkeypatch.setattr(anchor_reconcile, "_orgs", orgs)
    monkeypatch.setattr(anchor_reconcile, "_DECISIONS_QUEUED", set())
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(settings, "code_doc_anchors_reconcile_cycle_seconds", 3600)

    async def written() -> Any:
        with _over_http(loom, loom.ns):
            return await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=loom.org, namespace=loom.ns, source_uri=S, content=_named([key])
                )
            )

    out = run(written)
    assert [(w.code, w.key) for w in out.decision_warnings] == [("not_linked_yet", key)]

    def record() -> Any:
        return run(lambda: document_parses.records(loom.org, loom.ns, [S]))[S]

    rec = record()
    assert rec["parse_version"] == grammar.DECISIONS_SINCE_PARSE_VERSION - 1
    assert all(kind != "decisions" for kind, _ in rec["fm_links"])
    assert _edges(ch_client, loom, S) == []

    async def rest() -> dict[str, Any]:
        """Passes until the org's cycle ends and it rests; then the probe's watermark is
        put past the write, as a probe after it leaves it."""
        for _ in range(10):
            await anchor_reconcile.reconcile(AnchorPassResult(), until=time.monotonic() + 60)
            cur = await anchor_reconcile.reconcile_cursor(loom.org).read()
            if cur.get("rest_until"):
                break
        await anchor_reconcile._watermark(loom.org).write(
            {"version": time.time_ns(), "probed_at": iso(naive_utc_now())}
        )
        return dict(cur)

    resting = run(rest)
    assert resting["rest_until"] > iso(naive_utc_now() + timedelta(minutes=50))
    assert record()["parse_version"] == grammar.DECISIONS_SINCE_PARSE_VERSION - 1

    gate["open"] = True

    async def opened() -> dict[str, Any]:
        await anchor_reconcile.reconcile(AnchorPassResult(), until=time.monotonic() + 60)
        return dict(await anchor_reconcile.reconcile_cursor(loom.org).read())

    after = run(opened)
    n = _ordinal(loom, loom.ns, key)
    assert _edges(ch_client, loom, S) == [(loom.ns, key, n, n)]
    rec = record()
    assert rec["parse_version"] == grammar.PARSE_VERSION
    assert ("decisions", f"{loom.ns}/{key}") in [tuple(p) for p in rec["fm_links"]]
    assert after["rest_until"] == resting["rest_until"]


def test_argument_merges_into_text(loom: _Loom) -> None:
    """The keys of `decisions` are added after the list's last entry; the text's comments
    and other keys stay byte for byte, and a key the text names already is not added."""
    here = loom.decide(loom.ns, "Retry delay for failed parts")
    there = loom.decide(loom.dns, "Backoff for part retries")
    head = f"---\ntitle: Retries\ndecisions:\n  - {here}  # retry policy\n"
    tail = f"\n# reviewed weekly\nowner: ada\n---\n{S_TEXT}"
    sent = [f"{loom.address(there)}  # backoff", f"{loom.ns}/{here}"]
    out = loom.write(S, head + tail, decisions=sent)
    assert out["decision_warnings"] == []
    got = loom.post("knowledge.get", {"source_uri": S})
    assert got["content"] == head + f"  - {loom.address(there)}  # backoff\n" + tail
    assert [(e["state"], e["key"]) for e in got["rests_on"]] == [
        ("current", here),
        ("current", there),
    ]
