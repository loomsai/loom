"""A team namespace a member took up, for the tests of what the member's own namespace
is then answered from it: `memory.search` with `namespace_scope: taken_up` and
`context.pack` with the same field."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import unique_org

DEPLOY = "Production deploys go out on Tuesday after the release review."
ASKED = "production deploys go out on Tuesday after the release review"
# The rows of one namespace of a load test.
ROWS = 50_000


@dataclass
class Shared:
    """A team namespace its owner writes, and a member whose home is another namespace
    and who holds a viewer grant on the team's."""

    base: str
    org: str
    home: str
    team: str
    owner: str
    member: str
    member_subject: str

    def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        """One call; a call the namespace's rate limit refuses waits the time the refusal
        names and is sent again."""
        for _ in range(20):
            r = httpx.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=60.0,
            )
            if r.status_code != 429:
                break
            time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
        return r

    def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        out: dict[str, Any] = r.json()
        return out

    def write(self, key: str, value: str, *, home: bool = False, **more: Any) -> dict[str, Any]:
        """A row of the team namespace by its owner, or of the home namespace by the member."""
        token, namespace = (self.member, self.home) if home else (self.owner, self.team)
        body = {"namespace": namespace, "agent": "a", "memory_key": key, "value": value}
        return self.ok(token, "memory.set", {**body, **more})

    def take_up(self) -> None:
        self.ok(self.member, "namespace.mark_seen", {"namespace": self.team})

    def search(self, scope: str | None = "taken_up", query: str = ASKED, **more: Any) -> dict:
        """The member's search of the home namespace."""
        body = {"namespace": self.home, "agent": "a", "query": query, "auto_touch": False}
        if scope:
            body["namespace_scope"] = scope
        return self.ok(self.member, "memory.search", {**body, **more})

    def taken_up_hit(self, key: str, query: str = ASKED, **more: Any) -> dict[str, Any]:
        """The member's search, once it answers the team row `key` as a taken-up hit."""

        def answered() -> dict[str, Any] | None:
            out = self.search(query=query, **more)
            return out if key in [h["memory_key"] for h in out["taken_up_results"]] else None

        return wait_until(answered, max_wait=30.0, description=f"the taken-up hit {key}")

    def pack(self, scope: str | None = "taken_up", query: str = ASKED, **more: Any) -> dict:
        """The member's pack of the home namespace."""
        body = {"namespace": self.home, "agent": "a", "query": query}
        if scope:
            body["namespace_scope"] = scope
        return self.ok(self.member, "context.pack", {**body, **more})

    def taken_up_pack(self, key: str, query: str = ASKED, **more: Any) -> dict[str, Any]:
        """The member's pack, once its `taken_up_memories` section prints the team row
        `key`."""
        line = f"- [memory:{self.team}/{key} "

        def printed() -> dict[str, Any] | None:
            out = self.pack(query=query, **more)
            return out if line in out["sections"].get("taken_up_memories", "") else None

        return wait_until(printed, max_wait=30.0, description=f"the taken-up line of {key}")


def shared_namespace(control_plane_url: str, mint_test_token: Any) -> Shared:
    """A registered team namespace and a member with a viewer grant on it, in an
    organization of their own. The member has not taken the namespace up."""
    org = unique_org("taken-up")
    tag = uuid.uuid4().hex[:8]
    home, team = f"home-{tag}", f"team-{tag}"
    owner = mint_test_token(
        org=org, namespaces=[team], roles=["admin", "writer"], subject=f"owner-{tag}"
    )
    member = mint_test_token(org=org, namespaces=[home], roles=["writer"], subject=f"member-{tag}")
    s = Shared(control_plane_url, org, home, team, owner, member, f"member-{tag}")
    s.ok(owner, "namespace.register", {"namespace": team, "owner_email": f"owner-{tag}"})
    s.ok(owner, "grants.create", {"namespace": team, "subject": s.member_subject, "role": "viewer"})
    acl_change_adopted()
    return s


def seed(ch: Any, org: str, namespace: str, model: str, dim: int) -> None:
    """`ROWS` embedded rows of one namespace, written straight into ClickHouse."""
    key = "concat('fact/', toString(number))"
    value = "concat('The measured fact number ', toString(number), ' of the team.')"
    ch.command(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, actor, content_sha256)"
        f" SELECT {{org:String}}, {{ns:String}}, 'a', '-', '-', {key}, 'semantic', {value}, 1,"
        f" 'human:seed@example.com', lower(hex(SHA256({value})))"
        f" FROM numbers({ROWS})",
        parameters={"org": org, "ns": namespace},
    )
    vector = (
        f"arrayMap(j -> toFloat32((cityHash64(number, j) % 2000) / 1000.0 - 1.0), range({dim}))"
    )
    ch.command(
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim,"
        " embedding, memory_key_embedding, version)"
        f" SELECT {{org:String}}, {{ns:String}}, 'a', '-', '-', {key}, 'semantic', 'private',"
        f" {value}, {{model:String}}, {dim}, {vector}, arrayWithConstant({dim}, 0), 1"
        f" FROM numbers({ROWS})",
        parameters={"org": org, "ns": namespace, "model": model},
    )


def load_namespaces(
    control_plane_url: str, mint_test_token: Any, ch: Any, asked: str
) -> tuple[Shared, list[str]]:
    """A member who took up three team namespaces of `ROWS` embedded rows each, every one
    with one accepted row that answers `asked`, and one home row. The seeded rows are
    shown to be read: a search inside each team namespace answers one of them."""
    from server.embedding.fake import fake_model_name
    from server.settings import settings

    org = unique_org("taken-up-load")
    tag = uuid.uuid4().hex[:8]
    home, teams = f"home-{tag}", [f"team-{n}-{tag}" for n in range(3)]
    owner = mint_test_token(org=org, namespaces=teams, roles=["admin", "writer"], subject="owner")
    member = mint_test_token(org=org, namespaces=[home], roles=["writer"], subject=f"m-{tag}")
    s = Shared(control_plane_url, org, home, teams[0], owner, member, f"m-{tag}")
    # The label the server's embedder stores its vectors under: the dense leg reads no other.
    model = fake_model_name(settings.embedding_dim)
    for team in teams:
        s.ok(owner, "namespace.register", {"namespace": team, "owner_email": "owner"})
        s.ok(owner, "grants.create", {"namespace": team, "subject": f"m-{tag}", "role": "viewer"})
        seed(ch, org, team, model, settings.embedding_dim)
    acl_change_adopted()
    for n, team in enumerate(teams):
        s.ok(member, "namespace.mark_seen", {"namespace": team})
        row = {"agent": "a", "memory_key": "decisions/deploy-day"}
        value = f"The deploy day of team {n} is Tuesday after the release review."
        s.ok(owner, "memory.set", {"namespace": team, **row, "value": value})
    s.write("notes/own", "My own deploy checklist runs the smoke tests.", home=True)
    # Seeded under a label the server does not read, a test would measure one-row reads.
    for team in teams:
        inside = {"namespace": team, "agent": "a", "query": asked, "auto_touch": False}
        keys = [h["memory_key"] for h in s.ok(owner, "memory.search", inside)["results"]]
        assert any(key.startswith("fact/") for key in keys), (team, model, keys)
    return s, teams
