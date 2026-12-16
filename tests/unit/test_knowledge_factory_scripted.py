"""The scripted server the unit tests of the knowledge factory example run against: how
its script names a call, and the collection ops it plays."""

from __future__ import annotations

from typing import Any

import httpx

from tests.knowledge_factory_scripted import BASE, ORG, ScriptedLoom, coded, tokens

CREATE, LIST, DELETE = "collection.create", "collection.list", "collection.delete"
NAME = "col-kf-0a1b2c3d-metrics-glossary"


def post(loom: ScriptedLoom, op: str, key: str, **body: Any) -> httpx.Response:
    headers = {"authorization": f"Bearer {key}", "x-request-id": "r-1"}
    return loom(
        httpx.Request("POST", f"{BASE}/v1/{op}", headers=headers, json={"org": ORG, **body})
    )


def code(response: httpx.Response) -> tuple[int, str]:
    """The status of a refusal and the code in its detail."""
    return response.status_code, response.json()["detail"]["code"]


def test_a_stage_key_counts_the_calls_of_its_own_stage_only() -> None:
    loom, key = ScriptedLoom(), tokens()["reviewer"]
    loom.script[("setup", LIST, 1)] = coded(503, "BACKEND_UNAVAILABLE")
    loom.stage = "preflight"
    assert post(loom, LIST, key).status_code == 200
    loom.stage = "setup"
    assert post(loom, LIST, key).status_code == 503
    assert post(loom, LIST, key).status_code == 200
    assert [call["stage"] for call in loom.ops(LIST)] == ["preflight", "setup", "setup"]


def test_a_stage_key_is_read_before_the_key_of_the_op_alone() -> None:
    loom, key = ScriptedLoom(), tokens()["reviewer"]
    # The second call of the op is the first of its stage: both keys name it.
    loom.script[(LIST, 2)] = coded(503, "BACKEND_UNAVAILABLE")
    loom.script[("setup", LIST, 1)] = coded(429, "RATE_LIMITED")
    loom.script[(LIST, 3)] = coded(503, "BACKEND_UNAVAILABLE")
    loom.stage = "preflight"
    assert post(loom, LIST, key).status_code == 200
    loom.stage = "setup"
    assert post(loom, LIST, key).status_code == 429
    # A call no stage key names is answered by the key of the op alone.
    assert post(loom, LIST, key).status_code == 503


def test_a_collection_name_is_its_creators_and_is_never_free_after_its_delete() -> None:
    loom, keys = ScriptedLoom(), tokens()
    reviewer, reporter = keys["reviewer"], keys["reporter"]
    made = post(loom, CREATE, reviewer, namespace=NAME, description="a run's marker")
    assert (made.status_code, made.json()["created"]) == (200, True)
    # The creator's second create answers its own collection, unchanged.
    again = post(loom, CREATE, reviewer, namespace=NAME, description="another text")
    assert (again.status_code, again.json()["created"]) == (200, False)
    assert loom.state["collections"][NAME]["description"] == "a run's marker"
    assert code(post(loom, CREATE, reporter, namespace=NAME)) == (409, "COLLECTION_NAME_TAKEN")

    # The creator lists it as its admin, and a subject without a grant does not list it.
    listed = post(loom, LIST, reviewer).json()["collections"]
    assert [(entry["namespace"], entry["role"]) for entry in listed] == [(NAME, "admin")]
    assert post(loom, LIST, reporter).json()["collections"] == []

    assert code(post(loom, DELETE, reporter, namespace=NAME)) == (403, "AUTH_INSUFFICIENT")
    deleted = post(loom, DELETE, reviewer, namespace=NAME).json()
    assert deleted["deleted"] is True and deleted["erasure_id"] in loom.state["erasures"]
    assert post(loom, LIST, reviewer).json()["collections"] == []
    for key in (reviewer, reporter):
        assert code(post(loom, CREATE, key, namespace=NAME)) == (409, "COLLECTION_NAME_TAKEN")
