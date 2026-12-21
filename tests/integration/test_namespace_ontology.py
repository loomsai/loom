"""namespace.register_ontology and namespace.list_ontology over HTTP against the real
table: a relation's fields are stored and listed beside the seed vocabulary, each
registration is audited before and after, a retired seed relation stays listed, and the
role and spelling checks refuse."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from tests.integration._eventually import wait_until
from tests.integration._payloads import _post
from tests.integration._resources import unique_org

_SEED = {
    "references",
    "duplicate_of",
    "parent_of",
    "blocks",
    "fixes",
    "reverts",
    "backport_of",
    "caused_by",
    "mentions",
    "member_of",
    "moved_to",
}


class _Namespace:
    def __init__(self, url: str, mint: Any, prefix: str) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org(prefix), f"rel-{tag}"
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"ada-{tag}")
        self.writer = mint(
            org=self.org, namespaces=[self.ns], roles=["writer"], subject=f"wes-{tag}"
        )

    def ask(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        scope = {"org": self.org, "namespace": self.ns}
        return _post(self.url, token or self.admin, op, {**scope, **body})

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.ask(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    def relations(self, **body: Any) -> dict[str, dict[str, Any]]:
        entries = self.ok("namespace.list_ontology", kind="relation_verb", **body)["entries"]
        return {e["name"]: e for e in entries}


def test_a_registered_relation_is_listed_beside_the_seed_and_audited(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations")
    seeded = space.relations()
    assert set(seeded) == _SEED and {e["origin"] for e in seeded.values()} == {"seed"}
    assert seeded["fixes"]["created_by"] == "" and seeded["fixes"]["inverse"] == "fixed_by"

    out = space.ok(
        "namespace.register_ontology",
        kind="relation_verb",
        name="fixes",
        description="A change resolves an issue.",
        inverse="fixed_by",
        direction="item:change->item:issue",
        aliases=["closes"],
    )
    assert out["previous"]["origin"] == "seed" and out["entry"]["origin"] == "namespace"
    fixes = space.relations()["fixes"]
    assert {k: fixes[k] for k in ("inverse", "direction", "aliases", "origin", "from_types")} == {
        "inverse": "fixed_by",
        "direction": "item:change->item:issue",
        "aliases": ["closes"],
        "origin": "namespace",
        "from_types": ["item"],
    }
    assert fixes["created_by"].startswith("ada-")

    def audited() -> dict[str, Any]:
        rows = space.ok("audit.list", event_type="namespace.register_ontology", limit=10)["rows"]
        assert rows, "no audit row yet"
        return dict(json.loads(rows[0]["subject"]))

    subject = wait_until(audited, description="the registration's audit row")
    assert (subject["name"], subject["before"]["origin"], subject["after"]["origin"]) == (
        "fixes",
        "seed",
        "namespace",
    )
    assert subject["after"]["aliases"] == ["closes"]
    assert subject["after"]["description_chars"] == len("A change resolves an issue.")
    assert "created_by" not in subject["after"] and "A change" not in json.dumps(subject)


def test_a_retired_seed_relation_stays_listed_as_the_namespaces(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations-retire")
    space.ok(
        "namespace.register_ontology",
        kind="relation_verb",
        name="backport_of",
        status="tombstoned",
    )
    assert "backport_of" not in space.relations()
    retired = space.relations(status="tombstoned")
    assert list(retired) == ["backport_of"] and retired["backport_of"]["origin"] == "namespace"
    # The seed fields still apply to the namespace's entry, which sent none.
    assert retired["backport_of"]["aliases"] == ["backports"]
    assert "backport_of" not in space.relations(origin="seed", status=None)


def test_a_writer_cannot_register_and_a_taken_spelling_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations-refused")
    r = space.ask(
        "namespace.register_ontology",
        space.writer,
        kind="relation_verb",
        name="closes",
        inverse="closed_by",
    )
    assert r.status_code == 403, r.text[:300]
    r = space.ask(
        "namespace.register_ontology",
        kind="relation_verb",
        name="triggers",
        aliases=["causes"],
    )
    assert r.status_code == 422, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["field"]) == ("relation_alias_conflict", "aliases[0]")
    assert (
        detail["message"]
        == "Not registered: causes is already a spelling of the relation caused_by."
    )
    assert "closes" not in space.relations(status=None)
    assert "triggers" not in space.relations(status=None)
