"""Loom_search's knowledge hits drop what no reader uses —
the fusion `score`, the constant `source`, the ingestion `tags`, each evidence value
equal to its documented default, a chat `discussion`'s defaults and repeated title —
and keep the chunk text whole (a 300-char window loses the answer in about 30% of
relevant hits). `bodies` decides tags and text."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.api.models_discussion import DiscussionHit, Turn
from server.transport import lean_results as lr


def _payload() -> dict[str, Any]:
    return {
        "memory": {"results": []},
        "knowledge": {
            "results": [
                {
                    "source_uri": "loom://a",
                    "content": "The freeze starts two days before the cut.",
                    "tags": ["kind:runbook", "team:sre"],
                    "similarity": 0.52,
                    "namespace": "home",
                    "section": "Release > Freeze",
                    "score": 0.031,
                    "source": "knowledge",
                },
                {
                    "source_uri": "loom://b",
                    "content": "Other text.",
                    "tags": ["x"],
                    "similarity": 0.41,
                    "namespace": "team-alerts",
                    "score": 0.02,
                    "source": "knowledge",
                },
            ]
        },
    }


def test_default_drops_score_source_and_tags_and_keeps_text_and_address() -> None:
    """A hit without `next` keeps its namespace, the home one too: its `source_uri` and
    `namespace` are how a reader reads it whole."""
    out = lr.lean_search_result(_payload(), {"query": "q"}, home_ns="home")
    a, b = out["knowledge"]["results"]
    assert a == {
        "source_uri": "loom://a",
        "content": "The freeze starts two days before the cut.",
        "similarity": 0.52,
        "namespace": "home",
        "section": "Release > Freeze",
    }
    assert b["namespace"] == "team-alerts" and "tags" not in b and "score" not in b


@pytest.mark.parametrize("bodies", ["full", "unit"])
def test_full_bodies_keep_the_tags(bodies: str) -> None:
    out = lr.lean_search_result(_payload(), {"query": "q", "bodies": bodies}, home_ns="home")
    assert out["knowledge"]["results"][0]["tags"] == ["kind:runbook", "team:sre"]
    assert "score" not in out["knowledge"]["results"][0]


def test_no_bodies_drop_the_chunk_text() -> None:
    out = lr.lean_search_result(_payload(), {"query": "q", "bodies": "none"}, home_ns="home")
    assert all("content" not in h for h in out["knowledge"]["results"])
    assert out["knowledge"]["results"][0]["source_uri"] == "loom://a"


def test_conversation_hits_drop_msg_id_trim_ts_and_home_namespace() -> None:
    p = {
        "memory": {"results": []},
        "conversations": {
            "results": [
                {
                    "thread_id": "t1",
                    "msg_id": "m1",
                    "role": "user",
                    "content_excerpt": "is this a bug?",
                    # as the fan-out serves it: the section is an unconverted dump
                    "ts": datetime(2026, 7, 14, 16, 56, 50, 532000, tzinfo=UTC),
                    "namespace": "home",
                },
                {
                    "thread_id": "t2",
                    "msg_id": "m2",
                    "role": "assistant",
                    "content_excerpt": "yes",
                    "ts": datetime(2026, 7, 15, 1, 2, 3, tzinfo=UTC),
                    "namespace": "other",
                },
            ]
        },
    }
    out = lr.lean_search_result(p, {"query": "q"}, home_ns="home")
    a, b = out["conversations"]["results"]
    assert a == {
        "thread_id": "t1",
        "role": "user",
        "content_excerpt": "is this a bug?",
        "ts": "2026-07-14 16:56",
    }
    assert b["namespace"] == "other" and "msg_id" not in b
    full = lr.lean_search_result(
        {
            "memory": {"results": []},
            "conversations": {"results": [{"thread_id": "t", "msg_id": "m"}]},
        },
        {"query": "q", "bodies": "full"},
    )
    assert full["conversations"]["results"][0]["msg_id"] == "m"


def test_four_stale_anchors_lean_to_two_and_more() -> None:
    payload = _payload()
    anchors = [{"key": f"p{i}", "state": "changed"} for i in range(4)]
    payload["knowledge"]["results"][0]["stale_anchors"] = anchors
    out = lr.lean_search_result(payload, {"query": "q"}, home_ns="home")
    hit = out["knowledge"]["results"][0]
    assert hit["stale_anchors"] == anchors[:2] and hit["stale_anchors_more"] == 2
    assert payload["knowledge"]["results"][0]["stale_anchors"] == anchors  # the op keeps all four


def _evidence_hit(namespace: str = "home", **fields: Any) -> dict[str, Any]:
    """A document hit as `search.query` answers it, its evidence at the documented
    defaults and its `next` the read of its own whole document."""
    return {
        "ref": "doc:c62982a356cee578c1e577fc",
        "created_at": None,
        "authority": "unrated",
        "evidence": "discovery",
        "matched_by": ["words", "meaning"],
        "text_range": {"char_start": 19, "char_end": 120, "line_start": 3, "line_end": 4},
        "rerank_score": None,
        "ranked_by": "fusion",
        "next": {
            "op": "knowledge.get",
            "arguments": {"source_uri": "loom://a", "namespace": namespace},
        },
        "use_guidance": {
            "next_step": "validate_lead",
            "lifecycle": {
                "status": "current",
                "procedure_status": "not_applicable",
                "review_requirement": "unknown",
            },
        },
        "source_uri": "loom://a",
        "namespace": namespace,
        "content": "The freeze starts two days before the cut.",
        "source_modified_at": None,
        **fields,
    }


def _lean_hit(hit: dict[str, Any], **arguments: Any) -> dict[str, Any]:
    payload = {"memory": {"results": []}, "knowledge": {"results": [hit]}}
    asked = {"query": "q", **arguments}
    lean = lr.lean_search_result(payload, asked, home_ns="home", why=lambda h: "")
    return dict(lean["knowledge"]["results"][0])


@pytest.mark.parametrize("namespace", ["home", "team-alerts"])
def test_no_hit_renders_a_default_evidence_value(namespace: str) -> None:
    """Fails when a hit at default options renders `evidence`, `authority: unrated`,
    `ranked_by: fusion`, a null date, a `current` lifecycle status or the read of its own
    whole document, or leaves out the namespace a reader reads it whole by. The search's
    home namespace is not where a read that names none lands for every caller, so a hit
    there keeps its name too. The match kinds, the ref and the text range a reader passes
    back stay."""
    hit = _lean_hit(_evidence_hit(namespace))
    for key in ("evidence", "authority", "ranked_by", "created_at", "rerank_score", "next"):
        assert key not in hit, key
    assert "status" not in hit["use_guidance"]["lifecycle"]
    assert hit["use_guidance"]["lifecycle"]["procedure_status"] == "not_applicable"
    assert hit["ref"] and hit["matched_by"] == ["words", "meaning"] and hit["text_range"]
    assert (hit["source_uri"], hit["namespace"]) == ("loom://a", namespace)


def test_a_reader_not_told_to_read_by_address_keeps_the_default_next() -> None:
    """A connection whose `loom_search` description stops at its first paragraph (a
    compact-shaped profile) never reads that a hit without `next` is read whole by its
    address, so the hit keeps its default read; the other defaults still go."""
    payload = {"memory": {"results": []}, "knowledge": {"results": [_evidence_hit()]}}
    lean = lr.lean_search_result(payload, {"query": "q"}, home_ns="home", reads_by_address=False)
    hit = lean["knowledge"]["results"][0]
    assert hit["next"] == _evidence_hit()["next"]
    assert "authority" not in hit and "status" not in hit["use_guidance"]["lifecycle"]


def test_a_home_hit_that_keeps_its_next_leaves_out_its_namespace() -> None:
    """The kept `next` names the namespace: the hit does not repeat it."""
    past = {"source_uri": "loom://a", "namespace": "home", "known_as_of": "2026-01-01T00:00:00Z"}
    hit = _lean_hit(_evidence_hit(next={"op": "knowledge.get", "arguments": past}))
    assert hit["next"]["arguments"] == past and "namespace" not in hit


def test_an_explained_search_keeps_every_evidence_value() -> None:
    """`explain=true` keeps what ordered and graded each hit and its default read, for a
    caller asking why."""
    hit = _lean_hit(_evidence_hit("team-alerts"), explain=True)
    assert (hit["evidence"], hit["authority"], hit["ranked_by"]) == (
        "discovery",
        "unrated",
        "fusion",
    )
    assert hit["use_guidance"]["lifecycle"]["status"] == "current"
    assert hit["next"]["arguments"] == {"source_uri": "loom://a", "namespace": "team-alerts"}


def test_a_value_other_than_its_default_stays() -> None:
    hit = _evidence_hit(
        authority="primary",
        ranked_by="rerank:builtin:local",
        created_at="2026-12-03T14:04:00+00:00",
    )
    hit["use_guidance"]["lifecycle"]["status"] = "archived"
    lean = _lean_hit(hit)
    assert lean["authority"] == "primary" and lean["ranked_by"] == "rerank:builtin:local"
    assert lean["created_at"] == "2026-12-03T14:04:00+00:00"
    assert lean["use_guidance"]["lifecycle"]["status"] == "archived"


@pytest.mark.parametrize(
    "call",
    [
        # the document as it stood at another time
        {
            "op": "knowledge.get",
            "arguments": {
                "source_uri": "loom://a",
                "namespace": "home",
                "known_as_of": "2026-01-01T00:00:00+00:00",
            },
        },
        # another document, another namespace, another op
        {"op": "knowledge.get", "arguments": {"source_uri": "loom://b", "namespace": "home"}},
        {"op": "knowledge.get", "arguments": {"source_uri": "loom://a", "namespace": "other"}},
        {"op": "search.query", "arguments": {"page": "page/abc@20"}},
    ],
)
def test_a_next_naming_another_read_stays(call: dict[str, Any]) -> None:
    assert _lean_hit(_evidence_hit(next=call))["next"] == call


def test_a_chat_hit_names_each_author_once_with_the_passage_count() -> None:
    """A chat hit's per-passage authors render as the distinct names in passage order;
    `authors_total` still counts the passages."""
    authors = [
        {
            "name": "Ana Lima",
            "at": "2026-12-03T14:04:00+00:00",
            "permalink": "https://c.example.com/1",
        },
        {
            "name": "Bo Chen",
            "at": "2026-12-03T14:05:00+00:00",
            "permalink": "https://c.example.com/2",
        },
        {"name": "Ana Lima", "at": "2026-12-03T14:09:00+00:00", "permalink": None},
    ]
    hit = _lean_hit(_evidence_hit(locator={"authors": authors, "authors_total": 7}))
    assert hit["locator"] == {"authors": ["Ana Lima", "Bo Chen"], "authors_total": 7}


def _chat(**fields: Any) -> dict[str, Any]:
    """A chat's `discussion` on a hit as the op answers it: two of its three cited turns,
    the turn count and speakers, and every other field at its default."""
    turns = [
        Turn(turn_id=k, speaker=name, said_at=at, char_start=start, char_end=start + 40)
        for k, name, at, start in (
            (1, "Ana Lima", datetime(2026, 12, 3, 14, 4, tzinfo=UTC), 0),
            (3, "Bo Chen", datetime(2026, 12, 3, 14, 9, tzinfo=UTC), 80),
        )
    ]
    block = DiscussionHit(
        kind="chat",
        title="#ops thread",
        time_precision="turn",
        turns=turns,
        turn_count=3,
        speakers=["Ana Lima", "Bo Chen"],
        **fields,
    )
    return block.model_dump(mode="json")


def _chat_hit(**discussion: Any) -> dict[str, Any]:
    authors = [{"name": name, "at": None, "permalink": None} for name in ("Ana Lima", "Bo Chen")]
    return _evidence_hit(
        title="#ops thread",
        locator={"authors": [*authors, authors[0]], "authors_total": 3},
        discussion=_chat(**discussion),
    )


def test_a_chat_hit_leaves_out_its_discussion_defaults_and_title() -> None:
    """Fails when a chat hit's `discussion` renders a field at its default, in the block or
    in a cited turn, or the title the hit carries, or leaves out its speakers or turn
    count: a client fills a missing field from the declared default, and the hit's
    `locator.authors` and `locator.authors_total` are no default."""
    hit = _lean_hit(_chat_hit())
    turns = [
        {"turn_id": 1, "speaker": "Ana Lima", "said_at": "2026-12-03T14:04:00Z"},
        {"turn_id": 3, "speaker": "Bo Chen", "said_at": "2026-12-03T14:09:00Z"},
    ]
    for turn, start in zip(turns, (0, 80), strict=True):
        turn |= {"char_start": start, "char_end": start + 40}
    assert hit["discussion"] == {
        "kind": "chat",
        "time_precision": "turn",
        "turns": turns,
        "turn_count": 3,
        "speakers": ["Ana Lima", "Bo Chen"],
    }


def test_a_discussion_keeps_a_title_other_than_the_hits() -> None:
    """A title other than the hit's stays, as does a value other than its default, and
    `explain=true` keeps every value but the empty ones."""
    hit = _chat_hit(recording_files=2)
    hit["title"] = "Ops"
    hit["discussion"]["turns"][1]["recording_file"] = 2
    lean = _lean_hit(hit)["discussion"]
    assert lean["title"] == "#ops thread"
    assert lean["recording_files"] == 2 and lean["turns"][1]["recording_file"] == 2
    assert _lean_hit(_chat_hit(), explain=True)["discussion"] == lr.lean(_chat())


def test_the_op_keeps_every_evidence_value() -> None:
    """The lean result works on its own copy: the payload the op answered (and HTTP
    serves) keeps each default value, its `next` and each passage's author."""
    authors = [{"name": "Ana Lima", "at": None, "permalink": "https://c.example.com/1"}]
    hit = _evidence_hit(locator={"authors": authors, "authors_total": 1})
    payload = {"memory": {"results": []}, "knowledge": {"results": [hit]}}
    before = json.dumps(payload, sort_keys=True)
    lr.lean_search_result(payload, {"query": "q"}, home_ns="home")
    assert json.dumps(payload, sort_keys=True) == before
