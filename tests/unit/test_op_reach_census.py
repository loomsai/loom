"""The op reach census: every op declares a maturity, derives
a reach set, and has a reach path or says why not; the committed manifest
matches the tree; the `all` tier stays under its ceiling; the agent-controlled
standing-memory and forgetting verbs are on the core tier; the catalogue
carries the two additive fields."""

from __future__ import annotations

import asyncio
import json

import pytest

from scripts.codegen.op_reach_census import derive_static_reach, render_manifest
from server.core.paths import REPO_ROOT
from server.operations.base import MATURITIES
from server.operations.reach import (
    REACH_KINDS,
    STATIC_KINDS,
    catalogue_facets,
    has_reach,
    mcp_reach,
    op_reach,
)
from server.operations.reach_manifest import STATIC_REACH
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import (
    _MCP_ATOMIC_OPS,
    _MCP_CODE_CORE_OPS,
    _MCP_CORE_OPS,
    _MCP_HIDDEN_OPS,
    MCP_ASSISTANT_OPS,
    SYNTHETIC_TOOL_OPS,
    listed_under_all,
    op_toolsets,
)
from server.settings import settings
from server.transport import mcp_tools as mt

ALL_TIER_CEILING = 120


def _listing(toolset: str, code: bool) -> list[dict]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", toolset)
    monkey.setattr(settings, "mcp_code_tools", code)
    monkey.setattr(settings, "mcp_schema_profile", "standard")
    try:
        return asyncio.run(mt._tools_descriptor())
    finally:
        monkey.undo()


# ------------------------------------------------------------------ declarations


def test_every_op_declares_a_known_maturity():
    assert set(MATURITIES) == {"stable", "experimental"}
    bad = {op.name: op.maturity for op in ALL_OPERATIONS if op.maturity not in MATURITIES}
    assert not bad, bad


def test_every_op_reach_is_a_subset_of_the_kinds_and_http_only_is_exclusive():
    for op in ALL_OPERATIONS:
        reach = op.reach
        assert reach and reach <= REACH_KINDS, (op.name, reach)
        assert ("http_only" in reach) == (reach == {"http_only"}), (op.name, reach)


def test_census_gate_no_reach_path_means_not_stable():
    """The CI gate: an op only a raw /v1 POST reaches must say so with its
    maturity — declared, described and tested code with no caller is dark."""
    dark = sorted(
        op.name for op in ALL_OPERATIONS if not has_reach(op.name) and op.maturity == "stable"
    )
    assert not dark, f"ops with no reach path declared stable: {dark}"


def test_mcp_reach_derives_from_the_tier_frozensets():
    for name in _MCP_CORE_OPS | _MCP_CODE_CORE_OPS:
        assert {"mcp_core", "mcp_all"} <= op_reach(name), name
    for name in _MCP_ATOMIC_OPS:
        assert {"mcp_atomic", "mcp_all"} <= op_reach(name), name
    for name in _MCP_HIDDEN_OPS:
        assert not (op_reach(name) & {"mcp_core", "mcp_atomic", "mcp_all"}), name
    assert op_reach("blacklist.sweep") == {"dashboard", "sdk_method"}
    assert OPERATIONS_BY_NAME["blacklist.sweep"].maturity == "experimental"


def test_manifest_matches_the_tree():
    """SDK methods, examples/dev/scripts, integrations and dashboard call sites
    are scanned at test time; the committed table must equal the scan (regenerate with
    scripts/codegen/op_reach_census.py --write-manifest)."""
    derived = derive_static_reach(REPO_ROOT)
    assert derived == STATIC_REACH, {
        "missing": sorted(set(derived) - set(STATIC_REACH)),
        "stale": sorted(set(STATIC_REACH) - set(derived)),
        "changed": sorted(
            k for k in derived if k in STATIC_REACH and derived[k] != STATIC_REACH[k]
        ),
    }
    for kinds in STATIC_REACH.values():
        assert kinds and all(k in STATIC_KINDS for k in kinds)
        assert list(kinds) == [k for k in STATIC_KINDS if k in kinds], "manifest order is canonical"
    text = render_manifest(derived)
    assert "GENERATED" in text and text.count('": (') == len(derived)


def test_codegen_declarations_do_not_count_as_operator_examples(tmp_path):
    generators = tmp_path / "scripts/codegen"
    generators.mkdir(parents=True)
    (generators / "manifest.py").write_text('OPS = ("ops.health",)\n')
    operator = tmp_path / "scripts/inspect.py"
    operator.write_text('post("/v1/memory.get")\n')
    reach = derive_static_reach(tmp_path)
    assert "ops.health" not in reach
    assert reach["memory.get"] == ("sdk_example",)


def test_rust_methods_count_as_sdk_reach_without_counting_policy_literals(tmp_path):
    root = tmp_path / "sdk/rust/src"
    root.mkdir(parents=True)
    (root / "operations.rs").write_text(
        'self.call("blacklist.sweep", &request, options).await;\n'
        '// self.call("memory.get", &request, options).await;\n'
        'const POLICY: &str = "ops.health";\n'
    )
    assert derive_static_reach(tmp_path) == {"blacklist.sweep": ("sdk_method",)}


def test_scan_of_a_checkout_under_a_tests_directory_still_finds_reach(tmp_path):
    """Only `tests` and `test` directories inside the scanned tree are skipped;
    the checkout's own location does not matter."""
    root = tmp_path / "tests" / "loom"
    sdk = root / "sdk" / "python" / "loom"
    sdk.mkdir(parents=True)
    (sdk / "memory.py").write_text('PATH = "/v1/memory.pin"\n')
    (sdk / "tests").mkdir()
    (sdk / "tests" / "test_x.py").write_text('PATH = "/v1/memory.get"\n')
    derived = derive_static_reach(root)
    assert derived.get("memory.pin") == ("sdk_method",)
    assert "memory.get" not in derived


def test_a_test_beside_its_source_is_not_reach(tmp_path):
    """A dashboard test names ops in its fixtures; only the page source is reach."""
    src = tmp_path / "frontend" / "src"
    src.mkdir(parents=True)
    (src / "Page.tsx").write_text('post("/v1/memory.pin");\n')
    (src / "Page.test.tsx").write_text('post("/v1/memory.unpin");\n')
    derived = derive_static_reach(tmp_path)
    assert derived.get("memory.pin") == ("dashboard",)
    assert "memory.unpin" not in derived


def test_a_plugin_eval_stand_in_is_not_reach(tmp_path):
    """An eval case's fixed reply names ops the plugin does not call; only a file
    the integration runs is reach."""
    plugin = tmp_path / "integrations" / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "start.mjs").write_text('call("memory.pin");\n')
    fixtures = plugin / "evals" / "mocks" / "loom" / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "help.json").write_text('{"ops": [{"op": "memory.unpin"}]}\n')
    assert derive_static_reach(tmp_path) == {"memory.pin": ("plugin_hook",)}


def test_a_dashboard_call_site_is_a_quoted_path(tmp_path):
    """A quoted `/v1/<op>` posts the op; a bare op name (an audit label, a
    comment) and the test helpers do not."""
    src = tmp_path / "frontend" / "src"
    (src / "test").mkdir(parents=True)
    (src / "api.ts").write_text(
        'post("/v1/memory.pin", body);\n'
        "post(`/v1/memory.unpin`, body);\n"
        '// see "/v1/memory.lock"\n'
        "/** POST the bytes (`/v1/memory.touch?...`) */\n"
        'fetch("https://host/v1/memory.history", {}); // `/v1/memory.reject`\n'
        'onClick={() => pin()} // posts "/v1/memory.lock"\n'
        'bar(); /* "/v1/memory.demote" */ baz();\n'
        "const r = /^spaces\\//; post('/v1/memory.verify');\n"
        "<p>couldn't</p>\n"
        '// "/v1/memory.promote"\n'
        'const hint = "**/generated/**, third_party/**";\n'
        'post("/v1/memory.redact", body);\n'
        '{/* the drawer posts\n   post("/v1/memory.unlock") */}\n'
        'const LABEL = "memory.restore";\n'
    )
    (src / "test" / "stub.ts").write_text('post("/v1/memory.touch", {});\n')
    (src / "Page.test.tsx").write_text('post("/v1/memory.unlock", {});\n')
    derived = derive_static_reach(tmp_path)
    assert derived == {
        "memory.pin": ("dashboard",),
        "memory.unpin": ("dashboard",),
        "memory.redact": ("dashboard",),
        "memory.verify": ("dashboard",),
    }


def test_the_census_sources_add_no_reach(tmp_path):
    """The scan reads `scripts/`, the census's own home: its comments name no op."""
    source = REPO_ROOT / "scripts" / "codegen" / "op_reach_census.py"
    (tmp_path / "scripts" / "codegen").mkdir(parents=True)
    (tmp_path / "scripts" / "codegen" / source.name).write_text(source.read_text())
    assert derive_static_reach(tmp_path) == {}


def test_the_copy_rules_page_calls_the_four_ops_it_gives_no_reason_to_be_off():
    """The Copy rules page lists, saves, deletes, previews and runs a rule
    (frontend/src/api/copyRules.ts). Fails when one of the four still names a reason for
    having no dashboard control, or when the page no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    for name in (
        "memory.copy_rule.set",
        "memory.copy_rule.list",
        "memory.copy_rule.delete",
        "memory.copy_rule.run",
    ):
        assert "dashboard" in op_reach(name), name
        assert name not in NOT_IN_DASHBOARD, name


def test_manifest_finds_the_known_reach_paths():
    # SDK wrapper: sdk/python/loom/memory.py posts /v1/memory.pin
    assert "sdk_method" in op_reach("memory.pin")
    # example: examples/claude_agent_loop.py calls agent.memory.set(...)
    assert "sdk_example" in op_reach("memory.set")
    # plugin hook: loom-working-memory.mjs posts working_memory.append
    assert "plugin_hook" in op_reach("working_memory.append")
    # dashboard: frontend/src/api/admin.ts posts ops.health
    assert "dashboard" in op_reach("ops.health") and "plugin_hook" not in op_reach("ops.health")


def test_the_skills_page_decides_so_skill_decide_gives_no_reason_to_be_off_it():
    """The Skills page's decision bar and its Archive confirmation post `skill.decide`
    (frontend/src/api/skills.ts). Fails when the op still names a reason for having no
    dashboard control, or when the page no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    assert "dashboard" in op_reach("skill.decide")
    assert "skill.decide" not in NOT_IN_DASHBOARD


def test_the_worklist_card_reads_the_worklist_so_it_gives_no_reason_to_be_off_the_dashboard():
    """The Ask AI panel's worklist card posts `namespace.worklist`
    (frontend/src/api/assistant.ts). Fails when the op still names a reason for having no
    dashboard control, or when the card no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    assert "dashboard" in op_reach("namespace.worklist")
    assert "namespace.worklist" not in NOT_IN_DASHBOARD


def test_the_audit_card_reads_the_findings_history_so_it_gives_no_reason_to_be_off_the_dashboard():
    """The Ask AI panel's audit card posts `namespace.findings_history` for its "Over
    time" table (frontend/src/api/assistant.ts). Fails when the op still names a reason
    for having no dashboard control, or when the card no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    assert "dashboard" in op_reach("namespace.findings_history")
    assert "namespace.findings_history" not in NOT_IN_DASHBOARD


def test_the_reports_tab_reads_reports_so_they_give_no_reason_to_be_off_the_dashboard():
    """The Review queue's Reports tab lists reports and opens one
    (frontend/src/api/reports.ts). Fails when either read still names a reason for having
    no dashboard control, or when the tab no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    for name in ("knowledge.reports.list", "knowledge.reports.get"):
        assert "dashboard" in op_reach(name), name
        assert name not in NOT_IN_DASHBOARD, name


def test_an_opened_report_is_acted_on_so_its_writes_give_no_reason_to_be_off_the_dashboard():
    """The report dialog holds a maintainer's acts and the reporter's evidence
    (frontend/src/views/admin/ReportActions.tsx). Fails when either write still names a
    reason for having no dashboard control, or when the dialog no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    for name in ("knowledge.reports.update", "knowledge.reports.evidence"):
        assert "dashboard" in op_reach(name), name
        assert name not in NOT_IN_DASHBOARD, name


def test_the_tune_card_calls_tune_apply_so_it_gives_no_reason_to_be_off_the_dashboard():
    """The tune card's "Apply selected" dialog posts `namespace.tune_apply`
    (frontend/src/api/assistant.ts). Fails when the op still names a reason for having no
    dashboard control, or when the card no longer calls it."""
    from server.operations.dashboard import NOT_IN_DASHBOARD

    assert "dashboard" in op_reach("namespace.tune_apply")
    assert "namespace.tune_apply" not in NOT_IN_DASHBOARD


# ------------------------------------------------------------------ the exposed verbs


def test_core_lists_refuse_and_keeps_pin_and_lock_behind_loom_op():
    """Refuse is listed on core; keep is memory.set's `pinned`, and memory.pin
    and memory.lock stay callable through loom_op."""
    assert "blacklist.add" in _MCP_CORE_OPS and "mcp_core" in op_reach("blacklist.add")
    for name in ("memory.pin", "memory.lock"):
        assert name not in _MCP_CORE_OPS and name not in _MCP_HIDDEN_OPS, name
    listing = {t["name"]: t for t in _listing("core", False)}
    assert "loom_blacklist_add" in listing
    assert not {"loom_memory_pin", "loom_memory_lock"} & set(listing)
    memory_set = listing["loom_memory_set"]
    pinned = memory_set["inputSchema"]["properties"]["pinned"]
    assert "'always remember X'" in pinned["description"]
    assert "memory.lock (via loom_op)" in memory_set["description"]


# ------------------------------------------------------------------ the all tier


def test_all_tier_lists_stable_plus_curated_and_stays_under_the_ceiling():
    for code in (False, True):
        listed = _listing("all", code)
        names = {t["name"] for t in listed}
        assert len(listed) <= ALL_TIER_CEILING, len(listed)
        for op in ALL_OPERATIONS:
            if op.name in _MCP_HIDDEN_OPS or (op.name.startswith("code.") and not code):
                assert op.mcp_tool_name not in names, op.name
                continue
            expected = listed_under_all(op)
            assert (op.mcp_tool_name in names) == expected, (op.name, op.maturity)
    # core ⊆ all regardless of maturity
    core = {t["name"] for t in _listing("core", True)}
    assert core <= {t["name"] for t in _listing("all", True)}


def test_experimental_ops_are_callable_by_name_not_listed():
    exp = [
        op
        for op in ALL_OPERATIONS
        if op.maturity == "experimental" and op.name not in _MCP_HIDDEN_OPS
    ]
    assert exp, "the census marked ops experimental"
    names = {t["name"] for t in _listing("all", True)}
    for op in exp:
        curated = bool(mcp_reach(op.name) & {"mcp_core", "mcp_atomic"})
        assert (op.mcp_tool_name in names) == curated, op.name
    # listing is visibility only: the transport's call path reads the registry, not the roster
    assert all(op.name in OPERATIONS_BY_NAME for op in exp)


def test_every_catalogue_says_all_exactly_when_the_all_listing_lists_the_op():
    """`ops.capabilities` / `code.index_status` toolsets, the reach kinds and
    the `all` listing (code tools on) agree op by op."""
    listed = {t["name"] for t in _listing("all", True)}
    for op in ALL_OPERATIONS:
        on_all = op.mcp_tool_name in listed or (
            op.name in SYNTHETIC_TOOL_OPS and op.name not in _MCP_HIDDEN_OPS
        )
        assert ("all" in op_toolsets(op.name)) == on_all, op.name
        assert ("mcp_all" in mcp_reach(op.name)) == on_all, op.name
        assert listed_under_all(op) == on_all, op.name


# ------------------------------------------------------------------ catalogue


def test_catalogue_facets_are_additive_and_json_shaped():
    for op in ALL_OPERATIONS:
        f = catalogue_facets(op)
        assert set(f) == {"maturity", "reach", "toolsets"}
        assert f["maturity"] in MATURITIES and f["reach"] == sorted(op.reach)
        # The toolsets facet is the listing membership, sorted;
        # a hidden op is on none but the assistant roster; `all` only when the all
        # listing carries it
        assert f["toolsets"] == sorted(f["toolsets"])
        # `tasks` is the task inbox plane's own roster
        assert set(f["toolsets"]) <= {
            "all",
            "assistant",
            "atomic",
            "coding",
            "core",
            "tracker",
            "tasks",
        }
        if op.name in _MCP_HIDDEN_OPS:
            assert f["toolsets"] == (["assistant"] if op.name in MCP_ASSISTANT_OPS else [])
        assert ("all" in f["toolsets"]) == listed_under_all(op)
        assert ("core" in f["toolsets"]) == ("mcp_core" in op.reach)
        assert ("atomic" in f["toolsets"]) == ("mcp_atomic" in op.reach)
        json.dumps(f)


def test_census_script_check_passes_offline():
    from scripts.codegen import op_reach_census as mod

    assert mod.violations(ALL_OPERATIONS) == []
    table = mod.rows(ALL_OPERATIONS, None, None)
    assert len(table) == len(ALL_OPERATIONS) and all(r["calls_30d"] == "n/a" for r in table)
    assert mod.summary(table)["ops"] == len(ALL_OPERATIONS)
    assert "| op | reach |" in mod.render_table(table[:2], markdown=True)


def test_write_manifest_writes_the_committed_bytes_and_nothing_else(tmp_path, monkeypatch):
    """`--write-manifest` reproduces the ruff-formatted committed file byte for
    byte and returns without building the census (no ClickHouse read)."""
    import dataclasses

    from scripts.codegen import op_reach_census as mod

    out = tmp_path / "reach_manifest.py"
    monkeypatch.setattr(mod, "MANIFEST", dataclasses.replace(mod.MANIFEST, path=out))

    def no_counts(*_a, **_k):
        raise AssertionError("--write-manifest must not read call counts")

    monkeypatch.setattr(mod, "call_counts", no_counts)
    assert mod.main(["--write-manifest"]) == 0
    committed = REPO_ROOT / "server" / "operations" / "reach_manifest.py"
    assert out.read_bytes() == committed.read_bytes()
    with pytest.raises(SystemExit):
        mod.main(["--check", "--write-manifest"])


def test_check_compares_the_manifest_bytes(tmp_path, monkeypatch):
    """An unformatted manifest parses to the same table but is not what
    `--write-manifest` writes, so `--check` names it stale."""
    import dataclasses

    from scripts.codegen import op_reach_census as mod

    out = tmp_path / "reach_manifest.py"
    out.write_text(render_manifest(derive_static_reach(REPO_ROOT)))
    monkeypatch.setattr(mod, "MANIFEST", dataclasses.replace(mod.MANIFEST, path=out))
    assert mod.violations(ALL_OPERATIONS) == [
        f"{out} is stale — run python scripts/codegen/op_reach_census.py --write-manifest"
    ]
    assert mod.main(["--check"]) == 1


def test_call_counts_only_with_the_flag(monkeypatch, capsys):
    """No flag: no connection, calls are n/a. `--call-counts` reads through the
    server CLI's client and maps the rows."""
    import server.cli._ch as cli_ch
    from scripts.codegen import op_reach_census as mod

    seen: list[tuple[str, dict]] = []

    class FakeCH:
        async def query_all(self, sql, params):
            seen.append((sql, params))
            return [{"operation": "memory.set", "calls": 7, "last_ts": "2000-01-01", "agents": 2}]

    def fake_run_connected(run, **_declared):
        import asyncio

        return asyncio.run(run(FakeCH()))

    monkeypatch.setattr(cli_ch, "run_connected", fake_run_connected)
    assert mod.main(["--json"]) == 0
    assert seen == []
    assert json.loads(capsys.readouterr().out)["summary"]["uncalled_30d"] == "n/a"

    assert mod.call_counts(9) == {"memory.set": {"calls": 7, "last_ts": "2000-01-01", "agents": 2}}
    assert seen == [(mod.CALLS_SQL, {"days": 9})]


def test_census_ignores_installed_and_bundled_dependencies(tmp_path):
    from scripts.codegen.op_reach_census import _files

    for rel in ["node.ts", "node_modules/sdk/client.ts", "dist/bundle.js", ".venv/lib/client.py"]:
        target = tmp_path / "integrations" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('call("memory.set")')
    assert [p.name for p in _files(tmp_path, "integrations", (".ts", ".js", ".py"))] == ["node.ts"]
