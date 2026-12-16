"""memory.for_file against live ClickHouse: a stored file reference serves a row for the
path it names (that path, a tail of it, or an absolute path ending in it), never for
another directory's file of the same name; and with `include_taken_up` the lookup also
answers the rules of the namespaces the caller took up, each under its namespace."""

from __future__ import annotations

import statistics
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, overrides_adopted_sync, wait_until
from tests.integration._resources import unique_org
from tests.integration._taken_up import Shared

PATH = "shop/accounts/auth/models.py"
# key -> the `files` its row is written with
ROWS = {
    "exact": [PATH],
    "bare": ["models.py"],
    "tail": ["auth/models.py"],
    "absolute": ["/home/u/src/shop/shop/accounts/auth/models.py"],
    "same-name": ["shop/orders/migrations/models.py"],
    "same-tail": ["tests/auth/models.py"],
    "longer": ["vendor/shop/accounts/auth/models.py"],
    "root": ["Makefile"],
    "below-root": ["frontend/Makefile"],
    "absolute-below-root": ["/home/u/src/frontend/Makefile"],
}


def _served(base: str, token: str, org: str, namespace: str, path: str) -> set[str]:
    r = httpx.post(
        f"{base}/v1/memory.for_file",
        json={"org": org, "namespace": namespace, "path": path, "top_k": 50},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert r.status_code == 200, r.text
    return {h["memory_key"] for h in r.json()["hits"]}


def test_a_stored_reference_serves_its_row_for_the_path_it_names(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, namespace = unique_org("for-file-paths"), f"dev-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    for key, files in ROWS.items():
        r = httpx.post(
            f"{control_plane_url}/v1/memory.set",
            json={
                "org": org,
                "namespace": namespace,
                "agent": "claude-code",
                "memory_key": key,
                "value": f"The {key} note keeps its lock while it retries.",
                "files": files,
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text

    def served(path: str) -> set[str]:
        return _served(control_plane_url, token, org, namespace, path)

    # the path itself, a tail of it and an absolute path ending in it; neither another
    # directory's file of the same name nor a longer relative path
    named = {"exact", "bare", "tail", "absolute"}
    wait_until(lambda: served(PATH) == named, description=f"{PATH} to serve {sorted(named)}")
    assert served("./" + PATH) == named
    # another file of the same name is served the row that names a file by name alone
    assert served("shop/orders/models.py") == {"bare"}
    assert served("shop/orders/migrations/models.py") == {"same-name", "bare"}
    # a path with no directory is the root's file: an absolute path may end in any
    # directory's file of that name
    assert served("Makefile") == {"root"}
    assert served("frontend/Makefile") == {"below-root", "root", "absolute-below-root"}
    assert served("models.py") == {"bare"}


# --- the namespaces the caller took up ------------------------------------------------

FILE = "src/payments/charge.py"
RULE = "Payments code never logs card data."


@dataclass
class _Teams:
    """A member whose home is one namespace and who holds a grant on each of `names`,
    which a lead owns. The member has taken none of them up."""

    s: Shared
    names: list[str]
    lead: str

    def rule(self, namespace: str, key: str, value: str = RULE, **more: Any) -> dict[str, Any]:
        """A file rule of `namespace`, written by its lead."""
        tags = ["constraint", *more.pop("tags", [])]
        body = {"namespace": namespace, "agent": "a", "memory_key": key, "value": value}
        return self.s.ok(
            self.s.owner, "memory.set", {**body, "files": [FILE], "tags": tags, **more}
        )

    def take_up(self, *namespaces: str) -> None:
        for namespace in namespaces:
            self.s.ok(self.s.member, "namespace.mark_seen", {"namespace": namespace})

    def asked(self, token: str | None = None, **more: Any) -> dict[str, Any]:
        """One lookup by the member of the file from the home namespace, with the flag."""
        body = {"namespace": self.s.home, "path": FILE, "include_taken_up": True}
        return self.s.ok(token or self.s.member, "memory.for_file", {**body, **more})

    def for_file(self, token: str | None = None, **more: Any) -> dict[str, Any]:
        """The member's lookup, once it read what the member took up. A lookup whose
        take-up read or taken-up rows were cut at their bound says so in `degraded` and
        is asked again: its taken-up rows are missing whatever the namespaces hold."""

        def read() -> dict[str, Any] | None:
            out = self.asked(token, **more)
            return None if any("taken_up_" in note for note in out.get("degraded", [])) else out

        return wait_until(read, max_wait=30.0, description="a lookup that read the take-up")

    def served(self, wanted: set[tuple[str, str]], **more: Any) -> dict[str, Any]:
        """The member's lookup, once its hits are the rows `wanted` (namespace, key)."""

        def answered() -> dict[str, Any] | None:
            out = self.for_file(**more)
            return out if _rows(out) == sorted(wanted) else None

        return wait_until(answered, max_wait=30.0, description=f"the hits {sorted(wanted)}")


def _rows(out: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted((h["namespace"], h["memory_key"]) for h in out["hits"])


def _teams(base: str, mint_test_token: Any, count: int = 1, role: str = "viewer") -> _Teams:
    org = unique_org("for-file-taken-up")
    tag = uuid.uuid4().hex[:8]
    home, names = f"home-{tag}", [f"team-{n}-{tag}" for n in range(count)]
    lead = f"lead-{tag}"
    owner = mint_test_token(org=org, namespaces=names, roles=["admin", "writer"], subject=lead)
    member = mint_test_token(org=org, namespaces=[home], roles=["writer"], subject=f"member-{tag}")
    s = Shared(base, org, home, names[0], owner, member, f"member-{tag}")
    for name in names:
        s.ok(owner, "namespace.register", {"namespace": name, "owner_email": lead})
        s.ok(owner, "grants.create", {"namespace": name, "subject": s.member_subject, "role": role})
    acl_change_adopted()
    return _Teams(s, names, lead)


@pytest.fixture
def team(control_plane_url: str, mint_test_token: Any) -> _Teams:
    return _teams(control_plane_url, mint_test_token)


def test_a_taken_up_namespaces_rule_appears_with_its_author(team: _Teams) -> None:
    """Fails when the rule of a namespace the member took up is missing from the hits,
    carries another namespace or author, or prints without its namespace and author."""
    team.rule(team.s.team, "rules/no-card-data")
    team.take_up(team.s.team)
    out = team.served({(team.s.team, "rules/no-card-data")})
    [hit] = out["hits"]
    assert hit["actor"] == f"process:{team.lead}" and out["total"] == 1
    assert f'- Team rule (namespace "{team.s.team}", by {team.lead}, ' in out["rendered"]
    assert (
        out["rendered"].splitlines()[1].endswith(f"[constraint]: {RULE} [id: rules/no-card-data]")
    )
    assert "namespace=<the namespace its line names>" in out["rendered"].splitlines()[-1]
    [printed] = out["printed"]
    assert printed["namespace"] == team.s.team and printed["binding"] is True
    assert out["namespaces_skipped"] == []
    # Without the flag the request reads its own namespace alone.
    plain = team.for_file(include_taken_up=False)
    assert plain["hits"] == [] and plain["rendered"] == ""


def test_before_take_up_it_does_not(team: _Teams) -> None:
    """Fails when a grant alone, with no act of the member, brings the rule."""
    team.rule(team.s.team, "rules/no-card-data")

    def readable() -> bool:
        body = {"namespace": team.s.home, "path": FILE, "extra_namespaces": [team.s.team]}
        return _rows(team.s.ok(team.s.member, "memory.for_file", body)) == [
            (team.s.team, "rules/no-card-data")
        ]

    # The grant lets the member read the rule by naming its namespace.
    wait_until(readable, max_wait=30.0, description="the member to read the granted namespace")
    out = team.for_file()
    assert out["hits"] == [] and out["rendered"] == "" and out["namespaces_skipped"] == []


def test_a_person_without_the_grant_never_sees_it(team: _Teams, mint_test_token: Any) -> None:
    """Fails when a person of the organization who holds no grant on the namespace is
    answered its rule, with or without an attempt to take it up."""
    s = team.s
    team.rule(s.team, "rules/no-card-data")
    team.take_up(s.team)
    team.served({(s.team, "rules/no-card-data")})
    apart = f"apart-{uuid.uuid4().hex[:8]}"
    stranger = mint_test_token(org=s.org, namespaces=[apart], roles=["writer"], subject=apart)
    s.post(stranger, "namespace.mark_seen", {"namespace": s.team})
    out = team.for_file(stranger, namespace=apart)
    assert out["hits"] == [] and out["rendered"] == "" and out["namespaces_skipped"] == []


def test_a_proposal_does_not_appear(team: _Teams) -> None:
    """Fails when a proposed rule nobody accepted is answered or printed."""
    s = team.s
    proposed = "Payments code may log the last four digits of a card."
    wrote = team.rule(s.team, "rules/last-four", proposed, proposed=True)
    assert wrote["status"] == "proposed", wrote
    team.rule(s.team, "rules/no-card-data")
    team.take_up(s.team)
    # The accepted rule, written after the proposal, is answered: the proposal is not.
    out = team.served({(s.team, "rules/no-card-data")})
    assert "rules/last-four" not in out["rendered"] and proposed not in out["rendered"]


def test_three_taken_up_namespaces_each_show_a_rule_beside_two_extras(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the taken-up namespaces count against the two `extra_namespaces`, or
    when a rule of one of the five namespaces is missing."""
    teams = _teams(control_plane_url, mint_test_token, count=5)
    extras, taken = teams.names[:2], teams.names[2:]
    for name in teams.names:
        teams.rule(name, "rules/no-card-data")
    teams.take_up(*taken)
    wanted = {(name, "rules/no-card-data") for name in teams.names}
    out = teams.served(wanted, extra_namespaces=extras)
    assert out["total"] == 5 and out["namespaces_skipped"] == []
    # The named namespaces' rows first, then the taken-up ones, each naming its namespace.
    assert {h["namespace"] for h in out["hits"][:2]} == set(extras)
    assert {h["namespace"] for h in out["hits"][2:]} == set(taken)
    lines = out["rendered"].splitlines()
    assert sum(line.startswith("- Team rule (by ") for line in lines) == 2
    for name in taken:
        assert sum(f'- Team rule (namespace "{name}", by ' in line for line in lines) == 1
    assert (
        f'namespace=<the namespace its line names, else "{out["hits"][0]["namespace"]}">'
        in (lines[-1])
    )


def test_a_fourth_taken_up_namespace_is_named_as_skipped(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a fourth taken-up namespace is read, or is left out without a name."""
    teams = _teams(control_plane_url, mint_test_token, count=4)
    for name in teams.names:
        teams.rule(name, "rules/no-card-data")
    teams.take_up(*teams.names)

    def three() -> dict[str, Any] | None:
        out = teams.for_file()
        return out if len(out["hits"]) == 3 and len(out["namespaces_skipped"]) == 1 else None

    out = wait_until(three, max_wait=30.0, description="three namespaces read and one named")
    read = [h["namespace"] for h in out["hits"]]
    assert sorted([*read, *out["namespaces_skipped"]]) == sorted(teams.names)
    assert out["namespaces_skipped"][0] not in out["rendered"]


def test_a_rule_tagged_for_another_repository_is_not_printed(team: _Teams) -> None:
    """Fails when a rule tagged for one repository is answered to a request about
    another, or to one that names no repository, or when a rule with no `repo:` tag or
    with the request's is left out."""
    s = team.s
    team.rule(
        s.team, "rules/other", "The other repository keeps its own log format.", tags=["repo:other"]
    )
    team.rule(s.team, "rules/untagged", RULE)
    team.rule(s.team, "rules/this", "This repository masks card numbers.", tags=["repo:this"])
    team.take_up(s.team)
    out = team.served({(s.team, "rules/untagged"), (s.team, "rules/this")}, tags=["repo:this"])
    assert "rules/other" not in out["rendered"]
    # The request's other tags do not filter a taken-up namespace.
    assert _rows(team.for_file(tags=["repo:this", "no-row-has-this"])) == _rows(out)
    assert _rows(team.for_file()) == [(s.team, "rules/untagged")]
    assert _rows(team.for_file(tags=["repo:third"])) == [(s.team, "rules/untagged")]


def test_a_revoked_grant_stops_the_rule(team: _Teams) -> None:
    """Fails when the rule is still answered once the member's grant is revoked."""
    s = team.s
    team.rule(s.team, "rules/no-card-data")
    team.take_up(s.team)
    team.served({(s.team, "rules/no-card-data")})
    s.ok(s.owner, "grants.revoke", {"namespace": s.team, "subject": s.member_subject})
    acl_change_adopted()
    out = team.served(set())
    assert out["rendered"] == "" and out["namespaces_skipped"] == []


def test_the_callers_own_row_in_a_taken_up_namespace_appears_once(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when, on a deployment whose default reads every namespace of the caller, a
    row the member wrote in a taken-up namespace is answered twice, or the flag turns the
    member's own line into a team rule's."""
    team = _teams(control_plane_url, mint_test_token, role="writer")
    s = team.s
    row = {"namespace": s.team, "agent": "a", "memory_key": "rules/mine", "value": RULE}
    s.ok(s.member, "memory.set", {**row, "files": [FILE], "tags": ["constraint", "repo:this"]})
    team.take_up(s.team)
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="for-file-operator")

    def default_scope(**body: Any) -> httpx.Response:
        return httpx.post(
            f"{s.base}/v1/admin/settings.set",
            json={"name": "memory_search_default_namespace_scope", **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30.0,
        )

    assert default_scope(value="all_mine").status_code == 200
    try:
        # The lookup with the flag answers the same row from a process still on the
        # shipped scope, as a team rule's line: every process reads by the new scope first.
        overrides_adopted_sync()
        wanted = {(s.team, "rules/mine")}
        # Without the flag the row is the member's own from another namespace.
        plain = team.served(wanted, tags=["repo:this"], include_taken_up=False)
        assert f'- rules/mine (namespace "{s.team}")' in plain["rendered"]

        def own_read() -> dict[str, Any] | None:
            # A lookup whose read of the member's other namespaces was cut answers the
            # row as the team's.
            got = team.served(wanted, tags=["repo:this"])
            cut = any("other_namespaces_dropped" in note for note in got.get("degraded", []))
            return None if cut else got

        # With it the row is answered once, on the same line.
        out = wait_until(
            own_read, max_wait=30.0, description="a lookup that read the member's own rows"
        )
        assert out["total"] == 1 and out["rendered"] == plain["rendered"]
        assert out["rendered"].count("rules/mine") == 1 and "Team rule" not in out["rendered"]
    finally:
        cleared = default_scope(clear=True)
        assert cleared.status_code == 200, cleared.text
        overrides_adopted_sync()  # every process serves the shipped scope again


def test_a_taken_up_rule_is_receipted_and_served_under_its_namespace(
    team: _Teams, ch_client: Any
) -> None:
    """Fails when a printed taken-up rule leaves no read receipt or no served count, or
    leaves either under the home namespace."""
    s = team.s
    team.rule(s.team, "rules/no-card-data")
    team.take_up(s.team)
    # A lookup with no agent is counted as served for the client that names itself.
    team.served({(s.team, "rules/no-card-data")}, consumer="file-hook")
    receipts = (
        "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
        " AND namespace = {ns:String} AND operation = 'memory.for_file'"
    )
    served = (
        "SELECT sum(served) FROM loom.memory_served_daily WHERE org = {org:String}"
        " AND namespace = {ns:String}"
    )
    there, home = {"org": s.org, "ns": s.team}, {"org": s.org, "ns": s.home}

    def receipted() -> list[Any]:
        return ch_client.query(receipts, parameters=there).result_rows

    def counted() -> int:
        [[count]] = ch_client.query(served, parameters=there).result_rows
        return int(count)

    rows = wait_until(receipted, description="the printed rule's receipt")
    assert {key for (key,) in rows} == {"rules/no-card-data"}
    assert wait_until(counted, description="the printed rule's served count") >= 1
    assert not ch_client.query(receipts, parameters=home).result_rows
    assert ch_client.query(served, parameters=home).result_rows == [(0,)]


# --- stress ---------------------------------------------------------------------------

_SEEDED, _NAMING, _WARM_UP, _MEASURED = 20_000, 200, 10, 100


def _seed(ch: Any, org: str, namespace: str) -> None:
    """`_SEEDED` accepted rows of one namespace written straight into ClickHouse, the
    first `_NAMING` of them naming the file."""
    key = "concat('fact/', toString(number))"
    value = """concat('"The measured fact number ', toString(number), ' of the namespace."')"""
    ch.command(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, actor, content_sha256, files)"
        f" SELECT {{org:String}}, {{ns:String}}, 'a', '-', '-', {key}, 'semantic', {value}, 1,"
        f" 'human:seed@example.com', lower(hex(SHA256({value}))),"
        f" if(number < {_NAMING}, [{{file:String}}], [])"
        f" FROM numbers({_SEEDED})",
        parameters={"org": org, "ns": namespace, "file": FILE},
    )


@pytest.mark.slow
def test_three_taken_up_namespaces_add_at_most_their_two_bounded_reads_inside_the_budget(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when, over a home namespace and three taken-up namespaces of 20,000 rows
    each, 200 of each naming the file, the p95 of the lookup with the flag is above the
    p95 without it plus what the flag may add, or above the operation's p99 budget times
    the latency multiplier, or when fewer than nine in ten of the lookups with the flag
    answer two rows of every taken-up namespace. The flag adds two reads, made beside the
    request's own and each cut at `_TAKEN_UP_SECONDS`: what the caller took up, then one
    statement over the three namespaces, where a read of each namespace in turn would add
    a bound for each. Not every lookup answers all three, since a cut read answers none:
    the floor shows the reads ran."""
    from server.memory.api.ops_for_file import memory_for_file
    from server.memory.app.for_file import _TAKEN_UP_SECONDS
    from server.settings import settings

    teams = _teams(control_plane_url, mint_test_token, count=3)
    s = teams.s
    for name in [s.home, *teams.names]:
        _seed(ch_client, s.org, name)
    teams.take_up(*teams.names)

    def all_three(out: dict[str, Any]) -> bool:
        read = [h["namespace"] for h in out["hits"] if h["namespace"] != s.home]
        return sorted(read) == sorted(teams.names * 2)

    wait_until(lambda: all_three(teams.for_file()), max_wait=60.0, description="two rows of each")
    complete = 0

    def p95(flag: bool) -> float:
        nonlocal complete
        taken: list[float] = []
        for n in range(_WARM_UP + _MEASURED):
            started = time.perf_counter()
            out = teams.asked(include_taken_up=flag)  # one lookup each, cut or not
            if n < _WARM_UP:
                continue
            taken.append((time.perf_counter() - started) * 1000)
            assert len([h for h in out["hits"] if h["namespace"] == s.home]) == 8
            complete += flag and all_three(out)
        return statistics.quantiles(taken, n=20)[18]

    plain, flagged = p95(False), p95(True)
    print(
        f"p95 without={plain:.0f} ms with={flagged:.0f} ms over {_MEASURED} lookups each;"
        f" {complete} answered two rows of all three namespaces"
    )
    # A ratio of the two is no bound: a fast read without the flag makes any added read
    # look large. End to end the lookup is held to the server's own budget for it.
    budget = memory_for_file.budget_p99_ms * settings.latency_budget_multiplier
    assert flagged <= plain + 2 * _TAKEN_UP_SECONDS * 1000, (plain, flagged)
    assert flagged <= budget, (flagged, budget)
    assert complete >= _MEASURED * 9 // 10, f"{complete} of {_MEASURED} read all three namespaces"
