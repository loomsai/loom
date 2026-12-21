"""Who finds a mirrored copy in search and listing, against a running server that
requires sign-in: a copy a worker uploaded shared by link is found only by a reader its
list names, a copy shared so anyone may find it by every reader the list admits, and a
read by address serves each to every reader the list admits. A namespace administrator's
`discover_org_wide` shows the link-shared copy to every such reader in search too, and
`knowledge.access.explain` answers `not_discoverable` while it does not.

A domain share needs a reader whose domain an identity provider signed, which a running
server cannot be given; the org-wide class and the rollout gate are
`tests/unit/test_source_access_plan.py` and `tests/unit/test_discoverability.py`."""

from __future__ import annotations

import json
import secrets
from typing import Any

import httpx
import pytest

from tests.integration._resources import auth_on_sync
from tests.integration.fixtures.access import Principal, Probe, access, leak_probe
from tests.integration.test_source_worker_turn_ch import HOME, HOST

BEN = Principal("ben")
CY = Principal("cy")


def _signed_in(base: str) -> None:
    if not auth_on_sync(base):
        pytest.skip("who finds a mirrored copy is checked only where sign-in is required")


def _word() -> str:
    return f"kelp{secrets.token_hex(5)}"


def _text(word: str) -> str:
    return f"The {word} beacon marks the reef at the harbour mouth."


def _put(probe: Probe, document_id: str, word: str, listed: dict[str, Any]) -> None:
    put = probe.worker.put(document_id, _text(word), access=listed)
    assert put["status"] == "stored", put


def _finds(probe: Probe, principal: Principal, word: str) -> bool:
    found = probe.read(
        principal, "knowledge.search", {"query": f"{word} beacon reef", "coverage": "full"}
    )
    assert found.status_code == 200, found.text[:300]
    answer = found.json()
    # A copy search leaves out is never counted as one held back.
    assert answer["coverage"]["withheld"] == {}, answer["coverage"]
    return word in json.dumps(answer["results"])


def _lists(probe: Probe, principal: Principal, title: str) -> bool:
    listed = probe.read(principal, "knowledge.list", {"limit": 100})
    assert listed.status_code == 200, listed.text[:300]
    return title in listed.text


def _reads(probe: Probe, principal: Principal, document_id: str, word: str) -> bool:
    from server.knowledge.domain.assigned_source import assigned_uri

    source_id = probe.copy_uri.rsplit("#", 1)[1]
    got = probe.read(
        principal, "knowledge.get", {"source_uri": assigned_uri(source_id, document_id)}
    )
    assert got.status_code == 200, got.text[:300]
    answer = got.json()
    return bool(answer["found"]) and word in answer["content"]


def _as_admin(probe: Probe, op: str, body: dict[str, Any]) -> httpx.Response:
    """`op` as the namespace's administrator, the subject that assigned the source."""
    token = probe.mint(org=probe.org, namespaces=[HOME], roles=["admin"], subject=HOST)
    return httpx.post(
        f"{probe.base}/v1/{op}",
        json={"org": probe.org, "namespace": HOME, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )


def _discover_org_wide(probe: Probe, on: bool) -> httpx.Response:
    return _as_admin(
        probe, "knowledge.source.update", {"name": probe.source, "discover_org_wide": on}
    )


def _explained(probe: Probe, principal: Principal) -> dict[str, Any]:
    body = {"item": probe.address, "principal": principal.email}
    answer = _as_admin(probe, "knowledge.access.explain", body)
    assert answer.status_code == 200, answer.text[:300]
    return answer.json()


def test_a_link_shared_copy_is_found_only_by_a_reader_its_list_names(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy shared by link is found or listed by a reader no entry names, is
    not read by address, or when a copy shared so anyone may find it, or one that names
    the reader, is not found."""
    _signed_in(control_plane_url)
    probe = leak_probe(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        listed=access(anyone=True),
    )
    # Words that hold no other as a part, so a search for one finds its copy alone.
    link, public, named = probe.word, _word(), _word()
    _put(probe, f"probe-{public}", public, access(anyone=True, discoverability="public"))
    _put(probe, f"probe-{named}", named, access(BEN.email, anyone=True))
    for principal in (BEN, CY):
        assert not _finds(probe, principal, link), principal
        assert not _lists(probe, principal, probe.title), principal
        assert _reads(probe, principal, f"probe-{link}", link), principal
        assert _finds(probe, principal, public), principal
        assert _lists(probe, principal, f"Page probe-{public}"), principal
    assert _finds(probe, BEN, named) and not _finds(probe, CY, named)
    assert _reads(probe, CY, f"probe-{named}", named)


def test_an_administrator_shows_a_sources_link_shared_copies_in_search(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `discover_org_wide` does not show a link-shared copy to a reader its list
    admits, or turned off again leaves it shown, or when `knowledge.access.explain` does
    not say which: the reader reads the copy either way."""
    _signed_in(control_plane_url)
    probe = leak_probe(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        listed=access(anyone=True),
    )
    hidden = {"reads": True, "codes": ["namespace_grant", "anyone", "not_discoverable"]}
    assert not _finds(probe, BEN, probe.word)
    assert _explained(probe, BEN) == hidden
    turned = _discover_org_wide(probe, True)
    assert turned.status_code == 200, turned.text[:300]
    assert turned.json()["name"] == probe.source
    assert _finds(probe, BEN, probe.word) and _lists(probe, BEN, probe.title)
    assert _explained(probe, BEN) == {"reads": True, "codes": ["namespace_grant", "anyone"]}
    assert _discover_org_wide(probe, False).status_code == 200
    assert not _finds(probe, BEN, probe.word)
    assert _explained(probe, BEN) == hidden
