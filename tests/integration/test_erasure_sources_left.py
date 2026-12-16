"""A user erasure's status names the sources of collections no one can read now.

One organization holds a collection for each case, all created by the person who is then
erased, and three erasures: that person's, a second user's and a namespace's. Each test
reads the statuses and asserts on its own collection, so the tests pass in any order.

Skips without LOOM_BASE_URL and without the test end-user issuer."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests import end_user_issuer
from tests.integration._eventually import ACL_OPS, acl_change_adopted
from tests.integration._resources import ch_client_from_env, unique_org
from tests.integration._sources import NAME, seed_source

pytestmark = pytest.mark.slow

_SYNC = {"async_insert": 0, "wait_for_async_insert": 1, "insert_deduplicate": 0}


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    r = httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=180
    )
    if op in ACL_OPS and r.status_code == 200:
        acl_change_adopted()
    return r


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _mint(org: str, roles: list[str], subject: str, namespaces: tuple[str, ...] = ("*",)) -> str:
    """A token for the module's organization, which outlives one test."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=list(namespaces),
        roles=roles,
        ttl_seconds=1800,
        is_service_account=True,
    )


def _erase(base: str, admin: str, org: str, scope_type: str, scope_value: str) -> str:
    scope = {"scope_type": scope_type, "scope_value": scope_value, "requester": "ops"}
    out = _ok(base, admin, "erasure.request", {"org": org, **scope})
    assert out["status"] == "completed", out
    return str(out["erasure_id"])


def _directory_row(ch: Any, org: str, namespace: str, classification: str) -> None:
    """A collection's directory row with its classification, written before the server
    first reads the organization's restricted set."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = [org, namespace, "ops", "", [], True, "collection", "private", classification, now, now]
    ch.insert(
        "loom.namespaces",
        [row],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "description",
            "tags",
            "active",
            "kind",
            "visibility",
            "classification",
            "created_at",
            "updated_at",
        ],
    )


class _Org:
    """The organization after its three erasures, and the tokens that read it."""

    def __init__(self, base: str, ch: Any) -> None:
        self.base, self.ch = base, ch
        self.org, tag = unique_org("sources-left"), uuid.uuid4().hex[:6]
        org = self.org
        # The organization's administrator holds no grant on any collection here.
        self.admin = _mint(org, ["org_admin", "admin"], "boss")
        self.platform = _mint("*", ["platform_admin"], "operator")
        self.user = f"dana-{tag}"
        col = {
            name: f"col-{name}-{tag}"
            for name in (
                "only",
                "shared",
                "parent",
                "child",
                "group",
                "everyone",
                "service",
                "later",
                "restricted",
                "standard",
            )
        }
        self.col = col
        self.personal, self.plain = f"col-me-{tag}", f"team-{tag}"
        self.erased_namespace = f"scratch-{tag}"
        for classification in ("restricted", "standard"):
            _directory_row(ch, org, col[classification], classification)
        for name in ("only", "shared", "parent", "group", "everyone", "service", "later"):
            self.as_dana("collection.create", namespace=col[name])
        self.as_dana("collection.create", namespace=col["child"], parent=col["parent"])
        group = {"externalId": f"finance-{tag}", "members": [{"value": f"erin-{tag}"}]}
        made = httpx.post(
            f"{base}/scim/v2/Groups",
            json=group,
            headers={"Authorization": f"Bearer {self.admin}"},
            timeout=30,
        )
        assert made.status_code == 201, made.text
        acl_change_adopted()
        for name, subject in (
            ("shared", f"user:erin-{tag}"),
            ("parent", f"user:erin-{tag}"),
            ("group", f"group:finance-{tag}"),
            ("everyone", "everyone"),
            ("service", f"sa:sync-{tag}"),
        ):
            self.as_dana("grants.create", namespace=col[name], subject=subject, role="viewer")
        for namespace in (
            *(col[name] for name in col if name != "parent"),
            self.personal,
            self.plain,
        ):
            seed_source(ch, org, namespace)
        # A document no user wrote: the erasure of a person has no reason to touch it.
        self.document = {"namespace": col["only"], "source_uri": f"doc://kept-{tag}"}
        _ok(base, self.platform, "knowledge.add", {"org": org, **self.document, "content": "Kept"})
        self.documents_before = self.documents()
        self.first = _erase(base, self.admin, org, "user_id", self.user)
        self.second = _erase(base, self.admin, org, "user_id", f"nobody-{tag}")
        self.of_namespace = _erase(base, self.admin, org, "namespace", self.erased_namespace)

    def as_dana(self, op: str, **body: Any) -> dict[str, Any]:
        # An end-user token is short-lived: one for each call.
        token = end_user_issuer.mint(self.org, self.user)
        return _ok(self.base, token, op, {"org": self.org, **body})

    def documents(self) -> int:
        rows = self.ch.query(
            "SELECT count() FROM loom.documents FINAL WHERE org = {o:String}"
            " AND namespace = {n:String} AND superseded_at IS NULL",
            parameters={"o": self.org, "n": self.col["only"]},
        ).result_rows
        return int(rows[0][0])

    def status(self, erasure_id: str, token: str = "") -> dict[str, Any]:
        return _ok(self.base, token or self.admin, "erasure.status", {"erasure_id": erasure_id})

    def named(self, erasure_id: str = "") -> set[str]:
        """The collections the status names a source of, each as the one seeded source."""
        status = self.status(erasure_id or self.first)
        assert status["found"] is True and status["sources_without_reader_truncated"] is False
        listed = status["sources_without_reader"]
        assert all((s["name"], s["kind"]) == (NAME, "gdrive") for s in listed), listed
        return {s["namespace"] for s in listed}


@pytest.fixture(scope="module")
def org(control_plane_url: str) -> Iterator[_Org]:
    if not end_user_issuer.configured():
        pytest.skip("no test end-user issuer: run `python -m tests.end_user_issuer <dir>`")
    ch = ch_client_from_env(settings=_SYNC)
    try:
        yield _Org(control_plane_url, ch)
    finally:
        ch.close()


def test_erasing_the_only_reader_names_the_source_and_deletes_nothing(org: _Org) -> None:
    assert org.col["only"] in org.named()
    scope = {"org": org.org, "namespace": org.col["only"]}
    listed = _ok(org.base, org.platform, "knowledge.source.list", scope)
    assert [s["name"] for s in listed["sources"]] == [NAME], "the source stays active"
    assert org.documents_before == 1 and org.documents() == 1


def test_a_collection_with_another_reader_is_not_listed(org: _Org) -> None:
    assert org.col["shared"] not in org.named()


def test_a_reader_through_a_parent_collection_counts(org: _Org) -> None:
    assert org.col["child"] not in org.named()


def test_a_group_or_everyone_grant_counts_as_a_reader(org: _Org) -> None:
    assert not {org.col["group"], org.col["everyone"]} & org.named()


def test_a_collection_read_only_by_a_service_account_is_named(org: _Org) -> None:
    assert org.col["service"] in org.named()


def test_a_source_in_a_plain_namespace_is_not_listed(org: _Org) -> None:
    assert org.plain not in org.named()


def test_a_personal_collection_is_not_listed(org: _Org) -> None:
    assert org.personal not in org.named()


def test_a_namespace_erasure_lists_none(org: _Org) -> None:
    status = org.status(org.of_namespace)
    assert status["found"] is True and status["scope_type"] == "namespace"
    assert status["sources_without_reader"] == []
    assert status["sources_without_reader_truncated"] is False


def test_the_list_empties_when_a_reader_is_added(org: _Org) -> None:
    later = org.col["later"]
    grant = {"org": org.org, "namespace": later, "subject": "user:someone", "role": "viewer"}
    assert later in org.named()
    _ok(org.base, org.platform, "grants.create", grant)
    assert later not in org.named()


def test_a_second_user_erasure_shows_the_same_list(org: _Org) -> None:
    first, second = org.status(org.first), org.status(org.second)
    assert first["scope_value"] != second["scope_value"]
    assert second["sources_without_reader"] == first["sources_without_reader"]
    assert org.col["only"] in {s["namespace"] for s in second["sources_without_reader"]}


def test_a_restricted_collection_is_not_named_to_an_administrator_without_its_grant(
    org: _Org,
) -> None:
    # Two collections alike but for the classification of their directory rows: each
    # holds one live source and no grant.
    named = org.named()
    assert org.col["standard"] in named
    assert org.col["restricted"] not in named
    rows = org.ch.query(
        "SELECT namespace FROM loom.knowledge_sources FINAL WHERE org = {o:String}"
        " AND namespace IN {n:Array(String)} AND active ORDER BY namespace",
        parameters={"o": org.org, "n": [org.col["restricted"], org.col["standard"]]},
    ).result_rows
    assert [r[0] for r in rows] == sorted([org.col["restricted"], org.col["standard"]])


def test_a_caller_who_may_not_read_the_erasure_gets_not_found(org: _Org) -> None:
    namespace_admin = _mint(org.org, ["admin"], "lead", (org.plain,))
    elsewhere = _mint(unique_org("sources-left-other"), ["org_admin", "admin"], "boss")
    for token in (namespace_admin, elsewhere):
        status = org.status(org.first, token)
        assert status["found"] is False and status["scope_value"] is None
        assert status["sources_without_reader"] == []
        assert status["sources_without_reader_truncated"] is False


def test_an_organization_with_1500_sources_lists_100_and_says_truncated(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """1500 sources in 300 collections with no grant: 1000 are examined, 100 listed."""
    name, tag = unique_org("sources-left-many"), uuid.uuid4().hex[:6]
    admin = mint_test_token(org=name, namespaces=["*"], roles=["org_admin", "admin"])
    rows = [
        [name, f"col-{tag}-{c:03d}", f"source-{s}", "gdrive", "{}", "sealed", "alice", True]
        for c in range(300)
        for s in range(5)
    ]
    ch_client.insert(
        "loom.knowledge_sources",
        rows,
        column_names=[
            "org",
            "namespace",
            "name",
            "kind",
            "config_json",
            "credential_enc",
            "created_by",
            "active",
        ],
    )
    erasure = _erase(control_plane_url, admin, name, "user_id", f"nobody-{tag}")
    body = {"erasure_id": erasure}
    began = time.monotonic()
    status = _ok(control_plane_url, admin, "erasure.status", body)
    took = time.monotonic() - began
    listed = status["sources_without_reader"]
    assert len(listed) == 100 and status["sources_without_reader_truncated"] is True
    assert [(s["namespace"], s["name"]) for s in listed] == [(r[1], r[2]) for r in rows[:100]]
    assert took < 1.0, f"erasure.status took {took:.2f} s"
