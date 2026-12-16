"""A namespace erasure deletes every copy rule stored in the namespace or reading from
it, with the row of its last unattended run, and no other rule or run row.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import (
    grant_owner,
    needs_sign_in,
    ok,
    person,
    run_of,
    store_runs,
    utc,
)


@pytest.mark.slow
def test_an_erasure_of_either_namespace_deletes_the_rule(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("copy-rule-erasure"), uuid.uuid4().hex[:6]
    erased_team, team, kept_team = f"erased-team-{tag}", f"team-{tag}", f"kept-team-{tag}"
    erased_source, source = f"erased-notes-{tag}", f"notes-{tag}"
    alice = person(org, [erased_team, team, kept_team, erased_source, source], "alice")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    conditions = {"conditions": {"pinned": True}}

    def save(namespace: str, rule_id: str, from_namespace: str) -> None:
        body = {"rule_id": rule_id, "from_namespace": from_namespace, **conditions}
        ok(
            control_plane_url,
            alice,
            "memory.copy_rule.set",
            {"org": org, "namespace": namespace, **body},
        )

    save(erased_team, "into-erased", source)
    save(team, "from-erased", erased_source)
    save(kept_team, "kept", source)
    # A deleted rule's tombstone leaves with its namespace too.
    save(erased_team, "deleted", source)
    gone = {"org": org, "namespace": erased_team, "rule_id": "deleted"}
    assert ok(control_plane_url, alice, "memory.copy_rule.delete", gone)["deleted"] is True

    def stored() -> set[str]:
        """Every rule id the table holds for the org, tombstones and old versions included."""
        rows = ch_client.query(
            "SELECT DISTINCT rule_id FROM loom.memory_copy_rules WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
        return {str(r[0]) for r in rows}

    def erase(namespace: str) -> None:
        request = {"scope_type": "namespace", "scope_value": namespace, "requester": "sa:ops"}
        result = ok(control_plane_url, admin, "erasure.request", {"org": org, **request})
        assert result["status"] == "completed", result

    assert stored() == {"into-erased", "from-erased", "kept", "deleted"}
    erase(erased_team)
    assert stored() == {"from-erased", "kept"}
    erase(erased_source)
    assert stored() == {"kept"}
    kept = {"org": org, "namespace": kept_team}
    listed = ok(control_plane_url, alice, "memory.copy_rule.list", kept)
    assert [r["rule_id"] for r in listed["rules"]] == ["kept"]
    for namespace in (erased_team, team):
        scope = {"org": org, "namespace": namespace}
        assert ok(control_plane_url, alice, "memory.copy_rule.list", scope)["rules"] == []


class _Org:
    """A fresh org where `alice` saves copy rules and stores each one's last run, and an
    org administrator erases a namespace. Her consent to a schedule needs a server that
    requires sign-in."""

    def __init__(self, base: str, mint: Any, ch: Any) -> None:
        needs_sign_in(base)
        self.base, self.ch = base, ch
        self.org, self.tag = unique_org("copy-run-erasure"), uuid.uuid4().hex[:6]
        self.admin = mint(org=self.org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
        self.names: list[str] = []

    def name(self, stem: str) -> str:
        self.names.append(f"{stem}-{self.tag}")
        return self.names[-1]

    @property
    def alice(self) -> str:
        return person(self.org, self.names, "alice")

    def rule_with_a_run(self, namespace: str, rule_id: str, from_namespace: str) -> dict[str, Any]:
        """The rule saved enabled and scheduled, with a run stored as its last; the rule
        as listed."""
        scope = {"org": self.org, "namespace": namespace}
        body = {
            **scope,
            "rule_id": rule_id,
            "from_namespace": from_namespace,
            "conditions": {"pinned": True},
            "enabled": True,
        }
        saved = ok(self.base, self.alice, "memory.copy_rule.set", body)["rule"]
        grant_owner(self.base, self.org, "alice", from_namespace, namespace)
        consent = {"schedule_hours": 24, "schedule_revision": saved["revision"]}
        ok(self.base, self.alice, "memory.copy_rule.set", {**body, **consent})
        started = utc(saved["created_at"]) + timedelta(milliseconds=1)
        store_runs(self.ch, [run_of(self.org, namespace, rule_id, from_namespace, started)])
        one = {**scope, "rule_id": rule_id}
        [listed] = ok(self.base, self.alice, "memory.copy_rule.list", one)["rules"]
        assert listed["last_run"]["reason"] == "restricted", listed
        return dict(listed)

    def runs(self) -> set[tuple[str, str]]:
        """`(namespace, rule_id)` of every run row the table holds for the org, old
        versions included."""
        rows = self.ch.query(
            "SELECT DISTINCT namespace, rule_id FROM loom.memory_copy_rule_runs "
            "WHERE org = {org:String}",
            parameters={"org": self.org},
        ).result_rows
        return {(str(r[0]), str(r[1])) for r in rows}

    def erase(self, namespace: str) -> None:
        request = {"scope_type": "namespace", "scope_value": namespace, "requester": "sa:ops"}
        result = ok(self.base, self.admin, "erasure.request", {"org": self.org, **request})
        assert result["status"] == "completed", result


@pytest.mark.slow
def test_a_destination_erasure_deletes_the_run_state(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token, ch_client)
    erased, kept, source = org.name("erased-team"), org.name("kept-team"), org.name("notes")
    org.rule_with_a_run(erased, "into-erased", source)
    org.rule_with_a_run(kept, "kept", source)
    # A deleted rule's run row leaves with its namespace too.
    org.rule_with_a_run(erased, "deleted", source)
    gone = {"org": org.org, "namespace": erased, "rule_id": "deleted"}
    assert ok(control_plane_url, org.alice, "memory.copy_rule.delete", gone)["deleted"] is True
    assert org.runs() == {(erased, "into-erased"), (erased, "deleted"), (kept, "kept")}
    org.erase(erased)
    assert org.runs() == {(kept, "kept")}
    scope = {"org": org.org, "namespace": kept}
    [rule] = ok(control_plane_url, org.alice, "memory.copy_rule.list", scope)["rules"]
    assert (rule["rule_id"], rule["last_run"]["outcome"]) == ("kept", "refused")


@pytest.mark.slow
def test_a_source_erasure_deletes_the_run_state_of_every_rule_that_read_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The run rows are stored in the destinations, so a delete that selected by
    `namespace` alone would leave all of them."""
    org = _Org(control_plane_url, mint_test_token, ch_client)
    team, other, source = org.name("team"), org.name("other-team"), org.name("notes")
    erased = org.name("erased-notes")
    org.rule_with_a_run(team, "from-erased", erased)
    org.rule_with_a_run(other, "also-from-erased", erased)
    org.rule_with_a_run(team, "kept", source)
    assert org.runs() == {(team, "from-erased"), (other, "also-from-erased"), (team, "kept")}
    org.erase(erased)
    assert org.runs() == {(team, "kept")}
    scope = {"org": org.org, "namespace": team}
    [rule] = ok(control_plane_url, org.alice, "memory.copy_rule.list", scope)["rules"]
    assert (rule["rule_id"], rule["last_run"]["outcome"]) == ("kept", "refused")


@pytest.mark.slow
def test_a_namespace_name_used_again_after_an_erasure_lists_no_run_state(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token, ch_client)
    team, source = org.name("team"), org.name("notes")
    before = org.rule_with_a_run(team, "runbooks", source)
    assert before["next_due"] is not None
    org.erase(team)
    assert org.runs() == set()
    scope = {"org": org.org, "namespace": team}
    assert ok(control_plane_url, org.alice, "memory.copy_rule.list", scope)["rules"] == []
    # The same rule id saved under the name again starts with no run and no schedule.
    body = {"rule_id": "runbooks", "from_namespace": source, "conditions": {"pinned": True}}
    again = ok(control_plane_url, org.alice, "memory.copy_rule.set", {**scope, **body})
    assert again["rule"]["revision"] == 1
    [rule] = ok(control_plane_url, org.alice, "memory.copy_rule.list", scope)["rules"]
    assert (rule["last_run"], rule["next_due"], rule["schedule"]) == (None, None, None)
