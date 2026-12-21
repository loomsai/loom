"""Slack private channels over HTTP against a server that requires sign-in. A person with
a direct admin grant restricts the home namespace with `namespace.register`'s
`classification: "restricted"`, after which a viewer whose token claims `*` reads nothing
there. A member-access copy sits in the namespace's mirror under the list of the
channel's members: the member finds the thread, and a viewer who is not a member and a
bot do not. A namespace-access copy is the namespace's own document, which every reader
of the namespace finds, a bot included. A caller of another org never reads the copy.

The copies are installed as a private source's sync leaves them
(`tests/integration/_mirrored_copy.py`). Skips on a server without sign-in and runs in
CI's auth-on step; the sync turn that writes them is `tests/unit/test_slack_private_turn.py`."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._resources import auth_on_sync, seed_namespaces, unique_org

NS = "research"
ADMIN, MEMBER, OUTSIDER, WILD = "ada", "ana", "ben", "cy"
BOT = "sa:digest"
TEAM, CHANNEL = "T0123ABCD", "G0123ABCD"


def _thread(ts: str) -> str:
    from server.knowledge.domain.slack import thread_address

    return thread_address(TEAM, CHANNEL, ts)


class _Home:
    """The org's restricted home and a session for each of its people."""

    def __init__(self, base: str, mint: Any, ch_client: Any) -> None:
        self.base = base
        self.mint = mint
        self.org = unique_org("slack-private")
        seed_namespaces(
            ch_client,
            [
                {
                    "org": self.org,
                    "namespace": f"person-{name}",
                    "owner_email": name,
                    "contact_email": f"{name}@example.com",
                    "password_hash": "",
                }
                for name in (ADMIN, MEMBER, OUTSIDER, WILD)
            ],
        )

    def person(self, name: str, role: str = "viewer", *, claim: str = NS) -> str:
        return self.mint(
            org=self.org,
            namespaces=[claim],
            roles=[role],
            subject=name,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            ttl_seconds=1800,
        )

    def bot(self) -> str:
        return self.mint(org=self.org, namespaces=[NS], roles=["viewer"], subject=BOT)

    def post(self, token: str, op: str, body: dict[str, Any], org: str = "") -> httpx.Response:
        return httpx.post(
            f"{self.base}/v1/{op}",
            json={"org": org or self.org, "namespace": NS, **body},
            headers={"Authorization": f"Bearer {token}", "X-Loom-Session-Protection": "v1"},
            timeout=60,
        )

    def found(self, token: str, query: str) -> list[str]:
        """The addresses a search of the home answers, or [] for a refusal."""
        answer = self.post(
            token, "knowledge.search", {"query": query, "namespace_scope": "this", "top_k": 10}
        )
        if answer.status_code != 200:
            return []
        return [hit["source_uri"] for hit in answer.json()["results"]]


@pytest.fixture
def home(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> _Home:
    if not auth_on_sync(control_plane_url):
        pytest.skip("a restricted namespace and a mirrored copy are served only with sign-in")
    home = _Home(control_plane_url, mint_test_token, ch_client)
    admin = home.person(ADMIN, "admin")
    registered = home.post(admin, "namespace.register", {"owner_email": f"{ADMIN}@example.com"})
    assert registered.status_code == 200, registered.text[:300]
    for subject in (MEMBER, OUTSIDER, WILD, BOT):
        granted = home.post(admin, "grants.create", {"subject": subject, "role": "viewer"})
        assert granted.status_code == 200, granted.text[:300]
    restricted = home.post(
        admin,
        "namespace.register",
        {"owner_email": f"{ADMIN}@example.com", "classification": "restricted"},
    )
    assert restricted.status_code == 200, restricted.text[:300]
    assert restricted.json()["classification"] == "restricted"
    return home


def test_a_restricted_home_admits_only_a_token_that_names_it(home: _Home) -> None:
    """Fails when a viewer whose token claims `*` still reads the namespace once every
    process enforces the restriction, or when one whose token names it stops reading."""
    text = f"tidal survey {uuid.uuid4().hex[:8]}"
    _in_process.run(
        lambda: _mirrored_copy.document(home.org, NS, _thread("1700000000.000100"), text, title="t")
    )
    wild = home.person(WILD, claim="*")
    # Every process enforces the restriction within its classification cache's life.
    wait_until(lambda: home.found(wild, text) == [], max_wait=45, interval=1.0)
    refused = home.post(wild, "knowledge.search", {"query": text})
    assert refused.status_code in (403, 404), refused.text[:300]
    assert home.found(home.person(WILD), text) == [_thread("1700000000.000100")]


def test_a_member_access_copy_is_found_by_the_channels_member_alone(home: _Home) -> None:
    """Fails when the member the list names does not find the thread, or when a viewer
    of the namespace who is not a member, a bot granted viewer or a caller of another org
    does."""
    from server.knowledge.domain.access_list import AccessList

    word = f"kelp{uuid.uuid4().hex[:8]}"
    text = f"The {word} rollout waits for the second review."
    thread = _thread("1700000200.000300")
    _in_process.run(
        lambda: _mirrored_copy.install(
            home.org,
            NS,
            text,
            AccessList(emails=(f"{MEMBER}@example.com",)),
            kind="slack",
            item={"type": "channel", "id": CHANNEL},
            public_uri=thread,
            name="research-chat",
        )
    )
    # Each process keeps a namespace's sources for one refresh of the runtime overrides.
    overrides_adopted_sync()
    member = home.person(MEMBER)
    wait_until(lambda: home.found(member, word) == [thread])
    assert home.found(home.person(OUTSIDER), word) == []
    assert home.found(home.bot(), word) == []
    other_org = unique_org("slack-other")
    other = home.mint(org=other_org, namespaces=[NS], roles=["viewer"])
    got = home.post(other, "knowledge.get", {"source_uri": thread}, org=other_org)
    assert got.status_code != 200 or got.json()["found"] is False, got.text[:300]


def test_a_namespace_access_copy_is_found_by_every_reader_of_the_namespace(home: _Home) -> None:
    """Namespace access keeps the copy in the namespace: fails when a bot granted viewer
    or a viewer who is not a channel member does not find it."""
    word = f"reef{uuid.uuid4().hex[:8]}"
    thread = _thread("1700000400.000500")
    _in_process.run(
        lambda: _mirrored_copy.document(
            home.org, NS, thread, f"The {word} budget closes on Friday.", title="budget"
        )
    )
    assert home.found(home.bot(), word) == [thread]
    assert home.found(home.person(OUTSIDER), word) == [thread]
