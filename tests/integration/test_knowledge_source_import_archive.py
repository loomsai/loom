"""knowledge.source.import_archive against a server: an admin's dry run records a previewing
job that inspect lists to the namespace's admins alone, a second waits for it, and a
cancel stops it; a writer is refused, another writer's upload is not found, and an export
past knowledge_source_archive_max_bytes is refused with nothing written."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.knowledge.domain.slack_archive import MAX_ARCHIVE_PARTS, TOO_LARGE_REMEDY
from server.transport import gates
from tests.integration._archive import seed_chat_source, upload_part
from tests.integration._eventually import overrides_adopted_sync
from tests.integration._in_process import run
from tests.integration._payloads import _post
from tests.integration._resources import unique_org

OP = "knowledge.source.import_archive"
NAME = "eng-chat"


@dataclass(frozen=True)
class Chat:
    """A chat source in a fresh org, and tokens of its namespace at each role."""

    base: str
    org: str
    ns: str
    admin: str
    writer: str
    viewer: str

    def call(self, token: str, op: str = OP, **body: Any) -> httpx.Response:
        return _post(
            self.base, token, op, {"org": self.org, "namespace": self.ns, "name": NAME, **body}
        )

    def upload(self, token: str) -> str:
        return upload_part(self.base, token, self.org, self.ns, os.urandom(64))

    def jobs(self, token: str) -> list[dict[str, Any]]:
        r = self.call(token, "knowledge.source.inspect")
        assert r.status_code == 200, r.text[:300]
        return list(r.json()["archive_imports"])


@pytest.fixture
def chat(control_plane_url: str, mint_test_token: Any) -> Chat:
    org, ns = unique_org("archive-import"), f"chat-{uuid.uuid4().hex[:6]}"
    run(lambda: seed_chat_source(org, ns, NAME))

    def token(role: str) -> str:
        subject = f"archive-{role}-{uuid.uuid4().hex[:6]}"
        return mint_test_token(org=org, namespaces=[ns], roles=[role], subject=subject)

    return Chat(control_plane_url, org, ns, token("admin"), token("writer"), token("viewer"))


def _detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json()["detail"])


def test_a_dry_run_records_a_job_its_admins_see_and_a_second_waits(chat: Chat) -> None:
    """Fails when a dry run writes no previewing job, when inspect shows a job to a viewer,
    or when a source takes a second job while one is open."""
    probe = chat.call(chat.admin, dry_run=True)
    assert probe.status_code == 422, probe.text[:300]
    assert _detail(probe)["code"] == "MODE_REQUIRED"
    assert _detail(probe)["max_parts"] == MAX_ARCHIVE_PARTS and _detail(probe)["max_bytes"] > 0

    parts = [chat.upload(chat.admin), chat.upload(chat.admin)]
    r = chat.call(chat.admin, dry_run=True, upload_ids=parts, channels=["C0123ABCD"])
    assert r.status_code == 200, r.text[:300]
    job = r.json()["job"]
    assert re.fullmatch(r"ai_[0-9a-f]{24}", job["job_id"]) and job["state"] == "previewing"
    assert job["requested_by"] and not job["cancelled_by"]

    (listed,) = chat.jobs(chat.admin)
    assert (listed["job_id"], listed["state"]) == (job["job_id"], "previewing")
    assert chat.jobs(chat.viewer) == []

    again = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])
    assert again.status_code == 409, again.text[:300]
    assert _detail(again)["code"] == "IMPORT_IN_PROGRESS"
    assert (_detail(again)["job_id"], _detail(again)["state"]) == (job["job_id"], "previewing")

    stop = chat.call(chat.admin, cancel_job=job["job_id"])
    assert stop.status_code == 200, stop.text[:300]
    assert stop.json()["job"]["state"] == "cancelling" and stop.json()["job"]["cancelled_by"]
    (listed,) = chat.jobs(chat.admin)
    assert listed["state"] == "cancelling"
    # A cancelling job still holds the source until the worker ends it.
    third = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])
    assert third.status_code == 409 and _detail(third)["message"].endswith("wait for it to end")


def test_a_writer_is_refused_and_another_writer_s_upload_is_not_found(chat: Chat) -> None:
    """Fails when a writer records a job, or when an admin's dry run takes a part another
    writer uploaded or answers it otherwise than an id that does not exist."""
    theirs = chat.upload(chat.writer)
    refused = chat.call(chat.writer, dry_run=True, upload_ids=[theirs])
    assert refused.status_code == 403, refused.text[:300]
    assert _detail(refused)["code"] == gates.ROLE_REFUSAL_CODE

    taken = chat.call(chat.admin, dry_run=True, upload_ids=[theirs])
    absent = chat.call(chat.admin, dry_run=True, upload_ids=[str(uuid.uuid4())])
    assert taken.status_code == absent.status_code == 404, taken.text[:300]
    assert _detail(taken) == _detail(absent)
    assert _detail(taken)["message"] == "no upload of this id in the namespace"
    assert chat.jobs(chat.admin) == []


@pytest.fixture
def max_bytes(control_plane_url: str) -> Iterator[None]:
    """knowledge_source_archive_max_bytes at 10 on every process; cleared afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    name = "knowledge_source_archive_max_bytes"
    with httpx.Client(base_url=control_plane_url, timeout=10.0, headers=headers) as c:
        r = c.post("/v1/admin/settings.set", json={"name": name, "value": 10})
        assert r.status_code == 200, r.text[:300]
        overrides_adopted_sync()
        try:
            yield
        finally:
            r = c.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert r.status_code == 200, r.text[:300]
            overrides_adopted_sync()


def test_an_export_past_the_limit_is_refused_with_nothing_written(
    chat: Chat, max_bytes: None
) -> None:
    """Fails when an export past knowledge_source_archive_max_bytes records a job, or when
    the refusal does not say what to do about it."""
    r = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])

    assert r.status_code == 422, r.text[:300]
    detail = _detail(r)
    assert (detail["code"], detail["archive_bytes"], detail["max_bytes"]) == (
        "ARCHIVE_TOO_LARGE",
        64,
        10,
    )
    assert detail["message"].endswith(TOO_LARGE_REMEDY)
    assert chat.jobs(chat.admin) == []
