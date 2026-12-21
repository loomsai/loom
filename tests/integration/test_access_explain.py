"""`knowledge.access.explain` against a running server that requires sign-in: a namespace
admin is told, as reason codes, why a person can or cannot read a mirrored copy, and the
same answer comes over HTTP, MCP and `loom call`; nobody below a namespace admin may ask;
a copy of a person's own source answers a namespace admin as an item that does not exist,
and a platform admin explains it.

The copy is `leak_probe`'s (`tests/integration/fixtures/access.py`): a source assigned to
a worker uploads one document whose list names only `READER`. The personal source is
registered in this process, as a connection's sync leaves it. Skips on a server without
sign-in and runs in CI's auth-on step; the reads a running server cannot be made to fail
are `tests/unit/test_access_explain_op.py`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import auth_on_sync
from tests.integration.fixtures.access import READER, Principal, Probe, leak_probe

OP = "knowledge.access.explain"
ADMIN = Principal("dee", ("admin",))


def _signed_in(base: str) -> None:
    if not auth_on_sync(base):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")


def _http(base: str, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{OP}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _mcp(base: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": OP, "arguments": body}},
    }
    answered = httpx.post(
        f"{base}/mcp?toolset=all",
        json=call,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=60,
    )
    assert answered.status_code == 200 and "error" not in answered.json(), answered.text[:400]
    result = answered.json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def _cli(base: str, body: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> Any:
    from loom import cli

    capsys.readouterr()
    code = cli.main(["call", OP, "--data", json.dumps(body), "--server", base])
    out, err = capsys.readouterr()
    assert code == 0, err
    return json.loads(out)


def _body(probe: Probe, item: str, principal: str) -> dict[str, Any]:
    return {"org": probe.org, "namespace": probe.namespace, "item": item, "principal": principal}


@pytest.fixture
def probe(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> Probe:
    _signed_in(control_plane_url)
    return leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)


def test_an_admin_is_told_why_each_person_can_or_cannot_read_the_copy(
    probe: Probe, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the reader the list names, a person of the namespace it leaves out, or
    an address with no account is explained otherwise, when HTTP, MCP and `loom call`
    answer differently, or when an answer names the copy's title, text or address."""
    # A person of the namespace with a verified email whom the list leaves out.
    probe.bearer(Principal("ben"))
    admin = probe.bearer(ADMIN)
    monkeypatch.setenv("LOOM_API_KEY", admin)
    expected = {
        READER.email: {"reads": True, "codes": ["namespace_grant", "listed_email"]},
        "ben@example.com": {"reads": False, "codes": ["namespace_grant", "not_listed"]},
        "zed@example.com": {
            "reads": False,
            "codes": ["no_namespace_grant", "no_verified_email", "not_listed"],
        },
    }
    for principal, answer in expected.items():
        body = _body(probe, probe.address, principal)
        http = _http(probe.base, admin, body)
        assert http.status_code == 200, http.text[:300]
        assert http.json() == answer, principal
        mcp = _mcp(probe.base, admin, body)
        assert {key: mcp[key] for key in answer} == answer, mcp
        assert _cli(probe.base, body, capsys) == answer
        for trace in (probe.word, probe.title, probe.copy_uri):
            assert trace not in http.text + json.dumps(mcp), trace


def test_only_an_admin_of_the_namespace_may_ask(probe: Probe) -> None:
    """Fails when a writer of the namespace, the admin of another namespace or an admin
    of another org is answered, or when a refusal differs between an item that exists and
    one that does not."""
    body = _body(probe, probe.address, READER.email)
    absent = _body(probe, "docs/absent.md", READER.email)
    other_namespace = probe.mint(
        org=probe.org,
        namespaces=["elsewhere"],
        roles=["admin"],
        subject="ops-admin",
        is_service_account=False,
        session_id=uuid4().hex,
    )
    tokens = {
        "writer": probe.bearer(Principal("wes", ("writer",))),
        "other namespace": other_namespace,
        "other org": probe.bearer(Principal("eve", ("admin",), foreign=True)),
    }
    for who, token in tokens.items():
        held, missing = _http(probe.base, token, body), _http(probe.base, token, absent)
        assert held.status_code == missing.status_code == 403, (who, held.text[:300])
        assert held.json()["detail"]["code"] == missing.json()["detail"]["code"], who
        assert held.json()["detail"]["message"] == missing.json()["detail"]["message"], who
        assert probe.word not in held.text and probe.title not in held.text, who


def test_a_personal_copy_answers_a_namespace_admin_as_a_missing_item(
    probe: Probe, mint_test_token: Any
) -> None:
    """Fails when a namespace admin's answer for a copy of a person's own connected source
    differs by a byte from the one for an address nothing holds, or when a platform admin
    is not told why the reader its list names reads it."""
    item = f"personal/{probe.word}.md"
    _in_process.run(lambda: _personal_copy(probe, item))
    admin = probe.bearer(ADMIN)

    personal = _http(probe.base, admin, _body(probe, item, READER.email))
    missing = _http(probe.base, admin, _body(probe, "personal/absent.md", READER.email))
    assert personal.status_code == missing.status_code == 200, personal.text[:300]
    assert personal.content == missing.content
    assert personal.json() == {"reads": False, "codes": ["item_not_found"]}

    operator = mint_test_token(
        org="*", namespaces=["*"], roles=["platform_admin"], subject="operator"
    )
    seen = _http(probe.base, operator, _body(probe, item, READER.email))
    assert seen.status_code == 200, seen.text[:300]
    assert seen.json() == {"reads": True, "codes": ["namespace_grant", "listed_email"]}


async def _personal_copy(probe: Probe, item: str) -> None:
    """A connected source of the probe's namespace that the person `lee` owns, its
    current listing, and its copy of `item` in the namespace's mirror, listing `READER`."""
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.domain.sources import KnowledgeSource, mirror_uri
    from server.knowledge.store import mirrors, sources

    (mirror,) = (await mirrors.mirrors_of(probe.org, [probe.namespace], live_only=True)).keys()
    source = str(uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=probe.org,
            namespace=probe.namespace,
            name="lee-files",
            kind="gdrive",
            source_id=source,
            created_at=now,
            items=[{"type": "file", "id": "synthetic-file"}],
            access="mirrored",
            credential_mode="connected",
            owner_subject="lee",
            active=True,
        )
    )
    await mirrors.record_listing(probe.org, mirror, source, "lee-files", now)
    await _mirrored_copy.document(
        probe.org,
        mirror,
        mirror_uri(item, source),
        f"The {probe.word} plan stays private.",
        title="Private plan",
        access_json=to_json(AccessList(owner="lee", emails=(READER.email,))),
        tags=("source-id:" + source,),
    )
