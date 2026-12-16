"""scip_ts_paths.py: the workspace package list the converter shares, and the tsconfig
patch and restore round trip the TypeScript harness runs around scip-typescript."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", _HARNESS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _workspace(root: Path) -> None:
    (root / "package.json").write_text(json.dumps({"name": "app", "workspaces": ["packages/*"]}))
    shared = root / "packages" / "shared"
    (shared / "src").mkdir(parents=True)
    (shared / "src" / "index.ts").write_text("export const x = 1;\n")
    (shared / "package.json").write_text(
        json.dumps({"name": "@acme/shared", "exports": {".": "./dist/index.js"}})
    )
    # the same name again, later in path order: the first one names the package
    (root / "packages" / "zz-copy").mkdir()
    (root / "packages" / "zz-copy" / "package.json").write_text(
        json.dumps({"name": "@acme/shared"})
    )
    # not a package: a list, no name, a dependency, a dot-directory
    (root / "packages" / "odd").mkdir()
    (root / "packages" / "odd" / "package.json").write_text("[1, 2]")
    (root / "packages" / "anon").mkdir()
    (root / "packages" / "anon" / "package.json").write_text("{}")
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "package.json").write_text(json.dumps({"name": "dep"}))
    (root / ".cache" / "x").mkdir(parents=True)
    (root / ".cache" / "x" / "package.json").write_text(json.dumps({"name": "cached"}))
    web = root / "web"
    web.mkdir()
    (web / "package.json").write_text(json.dumps({"name": "web"}))
    (web / "tsconfig.json").write_text(
        '{\n  // comment\n  "compilerOptions": {"strict": true,},\n}\n'
    )


def test_the_converter_maps_packages_through_the_shared_list(tmp_path: Path) -> None:
    _workspace(tmp_path)
    paths = _load("scip_ts_paths")
    names = [
        (n, d.relative_to(tmp_path).as_posix()) for n, d, _ in paths.workspace_packages(tmp_path)
    ]
    assert names == [
        ("app", "."),
        ("@acme/shared", "packages/shared"),
        ("@acme/shared", "packages/zz-copy"),
        ("web", "web"),
    ]
    conv = _load("scip_to_delta")
    assert conv.ts_package_dirs(tmp_path) == {
        "app": "",
        "@acme/shared": "packages/shared",
        "web": "web",
    }
    assert conv.ts_package_dirs(None) == {} and conv.ts_package_dirs(tmp_path / "no") == {}


def _proc(root: Path, *flags: str, timeout: float | None = None):
    return subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_paths.py"), str(root), *flags],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
    )


def _run(root: Path, *flags: str) -> str:
    return _proc(root, *flags).stdout


def test_patch_then_restore_puts_every_tsconfig_back(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    original = tsconfig.read_bytes()

    assert "+1 paths" in _run(tmp_path, "--dry-run")
    assert tsconfig.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()

    _run(tmp_path)
    cfg = json.loads(tsconfig.read_text())
    assert cfg["compilerOptions"]["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert cfg["compilerOptions"]["strict"] is True
    assert (tmp_path / "web" / "tsconfig.json.scip-bak").read_bytes() == original

    assert "restored 1 tsconfig(s)" in _run(tmp_path, "--restore")
    assert tsconfig.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()


def test_patch_keeps_inherited_paths_and_their_base(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "index.ts").write_text("export const i = 1;\n")
    # No baseUrl: the base's paths resolve from the base's own directory.
    (tmp_path / "tsconfig.base.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@local/internal": ["./internal/index.ts"]}}})
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps({"extends": "../tsconfig.base.json"})
    )
    # A baseUrl the package sets itself: the added paths are written against it.
    api = tmp_path / "api"
    api.mkdir()
    (api / "package.json").write_text(json.dumps({"name": "api"}))
    (api / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"baseUrl": "src", "paths": {"~/*": ["*"]}}})
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web == {
        "paths": {
            "@acme/shared": ["../packages/shared/src/index.ts"],
            "@local/internal": ["../internal/index.ts"],
        }
    }
    api_options = json.loads((api / "tsconfig.json").read_text())["compilerOptions"]
    assert api_options == {
        "baseUrl": "src",
        "paths": {"@acme/shared": ["../../packages/shared/src/index.ts"], "~/*": ["*"]},
    }


def test_a_cycle_through_array_extends_ends_where_typescript_stops_it(tmp_path: Path) -> None:
    _workspace(tmp_path)
    for name, others in (("a", ["b", "c"]), ("b", ["a", "c"]), ("c", ["a", "b"])):
        (tmp_path / f"{name}.json").write_text(
            json.dumps({"extends": [f"./{o}.json" for o in others]})
        )
    (tmp_path / "web" / "tsconfig.json").write_text(json.dumps({"extends": "../a.json"}))

    # the walk keeps the configs it has entered, as TypeScript's resolution
    # stack does (TS18000); a depth cap alone is exponential over arrays
    assert "patched 1 tsconfig(s)" in _proc(tmp_path, timeout=20).stdout


def test_a_base_with_a_byte_order_mark_still_gives_its_paths(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "index.ts").write_text("export const i = 1;\n")
    (tmp_path / "tsconfig.base.json").write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {"compilerOptions": {"paths": {"@local/internal": ["./internal/index.ts"]}}}
        ).encode()
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps({"extends": "../tsconfig.base.json"})
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web["paths"]["@local/internal"] == ["../internal/index.ts"]
    assert "@acme/shared" in web["paths"]


def test_an_extends_that_cannot_be_followed_leaves_the_package_unpatched(tmp_path: Path) -> None:
    _workspace(tmp_path)
    web = tmp_path / "web" / "tsconfig.json"
    web.write_text(json.dumps({"extends": "@co/tsconfig/base"}))
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "package.json").write_text(json.dumps({"name": "bad"}))
    (bad / "tsconfig.json").write_text(json.dumps({"extends": "../broken.json"}))
    (tmp_path / "broken.json").write_text("{ not json")
    original = web.read_bytes()

    out = _proc(tmp_path)
    assert web.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()
    assert not (bad / "tsconfig.json.scip-bak").exists()
    assert "extends not followed" in out.stderr
    assert "patched 0 tsconfig(s)" in out.stdout


def test_config_dir_is_matched_in_any_case(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "tsconfig.base.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@l/*": ["${ConfigDir}/internal/*"]}}})
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps(
            {"extends": "../tsconfig.base.json", "compilerOptions": {"baseUrl": "${CONFIGDIR}/src"}}
        )
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web["paths"]["@acme/shared"] == ["../../packages/shared/src/index.ts"]
    assert web["paths"]["@l/*"] == ["${ConfigDir}/internal/*"]


def test_restore_gives_back_the_bytes_of_a_crlf_tsconfig(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    tsconfig.write_bytes(b'{\r\n  "compilerOptions": {"strict": true}\r\n}\r\n')
    original = tsconfig.read_bytes()

    _run(tmp_path)
    assert (tmp_path / "web" / "tsconfig.json.scip-bak").read_bytes() == original
    _run(tmp_path, "--restore")
    assert tsconfig.read_bytes() == original


def _kit(root: Path, web_paths: dict[str, list[str]]) -> Path:
    """A workspace package with a root and a subpath export, and a consumer
    whose own tsconfig sets `web_paths`."""
    _workspace(root)
    kit = root / "packages" / "kit"
    (kit / "src").mkdir(parents=True)
    (kit / "src" / "index.ts").write_text("export const kit = 1;\n")
    (kit / "src" / "feature.ts").write_text("export const feature = 1;\n")
    (kit / "package.json").write_text(
        json.dumps(
            {
                "name": "@acme/kit",
                "exports": {".": "./dist/index.js", "./feature": "./dist/feature.js"},
            }
        )
    )
    web = root / "web" / "tsconfig.json"
    web.write_text(json.dumps({"compilerOptions": {"paths": web_paths}}))
    return web


def test_alias_in_effect_keeps_a_subpath_its_wildcard_matches(tmp_path: Path) -> None:
    # TypeScript tries an exact key before any pattern (matchPatternOrExact),
    # so an added `@acme/kit/feature` would take the import from `@acme/kit/*`
    web = _kit(tmp_path, {"@acme/kit/*": ["./local/*.ts"]})

    _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/*": ["./local/*.ts"],
    }


def test_alias_in_effect_that_does_not_match_leaves_the_subpath_added(tmp_path: Path) -> None:
    # neither pattern fits around `@acme/kit/feature`: one prefix differs,
    # the other suffix does, and a key with two stars matches nothing
    configured = {
        "@acme/other/*": ["./other/*"],
        "@acme/kit/*/x": ["./x/*"],
        "@acme/*/*": ["./two/*"],
    }
    web = _kit(tmp_path, configured)

    _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/feature": ["../packages/kit/src/feature.ts"],
        **configured,
    }


def test_alias_in_effect_keeps_its_exact_key(tmp_path: Path) -> None:
    web = _kit(tmp_path, {"@acme/kit/feature": ["./local/feature.ts"]})

    assert "+2 paths" in _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/feature": ["./local/feature.ts"],
    }


def test_a_named_config_is_patched_and_restored_alone(tmp_path: Path) -> None:
    """`--config` names the files the indexer reads; only those change."""
    _workspace(tmp_path)
    web = tmp_path / "web"
    build = web / "tsconfig.build.json"
    build.write_bytes(b'{"compilerOptions": {"strict": true},\r\n "include": ["src"]}\r\n')
    original = build.read_bytes()
    beside = (web / "tsconfig.json").read_bytes()

    out = _run(tmp_path, "--config", "web/tsconfig.build.json")
    assert "web/tsconfig.build.json: +1 paths" in out and "patched 1 tsconfig(s)" in out
    cfg = json.loads(build.read_text())
    assert cfg["compilerOptions"]["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert (web / "tsconfig.json").read_bytes() == beside
    assert not (web / "tsconfig.json.scip-bak").exists()

    assert "restored 1" in _run(tmp_path, "--config", "web/tsconfig.build.json", "--restore")
    assert build.read_bytes() == original
    assert sorted(p.name for p in web.iterdir()) == [
        "package.json",
        "tsconfig.build.json",
        "tsconfig.json",
    ]


def _chained(root: Path) -> list[str]:
    """`web/tsconfig.build.json` extends `web/tsconfig.json`, and a config
    in `@acme/shared` extends `web/tsconfig.json` from another package; all
    three are selected."""
    _workspace(root)
    web = root / "web"
    (web / "src").mkdir()
    (web / "src" / "index.ts").write_text("export const w = 1;\n")
    (web / "package.json").write_text(
        json.dumps({"name": "web", "exports": {".": "./dist/index.js"}})
    )
    (web / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@local/*": ["./local/*"]}}})
    )
    (web / "tsconfig.build.json").write_text(json.dumps({"extends": "./tsconfig.json"}))
    shared = root / "packages" / "shared"
    (shared / "tsconfig.build.json").write_text(json.dumps({"extends": "../../web/tsconfig.json"}))
    return ["web/tsconfig.json", "web/tsconfig.build.json", "packages/shared/tsconfig.build.json"]


def _options(path: Path) -> dict:
    return json.loads(path.read_text())["compilerOptions"]


def test_a_named_config_over_a_rewritten_tsconfig_reads_what_the_project_wrote(
    tmp_path: Path,
) -> None:
    """A selected config is computed from the configs as the project wrote
    them: one that extends a rewritten `tsconfig.json` carries that file's
    own aliases and its own workspace entries, never the entries added for
    the parent, and the result is the same in either order."""
    results = []
    for order in (1, -1):
        root = tmp_path / f"order{order}"
        root.mkdir()
        selected = _chained(root)
        originals = {rel: (root / rel).read_bytes() for rel in selected}
        flags = [arg for rel in selected[::order] for arg in ("--config", rel)]
        assert "patched 3 tsconfig(s)" in _run(root, *flags)
        results.append({rel: _options(root / rel) for rel in selected})
        _run(root, *flags, "--restore")
        assert {rel: (root / rel).read_bytes() for rel in selected} == originals
        assert not list(root.rglob("*.scip-bak"))
    assert results[0] == results[1]
    got = results[0]
    assert got["web/tsconfig.json"]["paths"] == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@local/*": ["./local/*"],
    }
    # Same package: the same entries as its parent, each once.
    assert got["web/tsconfig.build.json"]["paths"] == got["web/tsconfig.json"]["paths"]
    # Another package: `web` is added for it, the parent's `@acme/shared`
    # (this package's own name) is not, and the alias resolves from `web`.
    assert got["packages/shared/tsconfig.build.json"]["paths"] == {
        "web": ["../../web/src/index.ts"],
        "@local/*": ["../../web/local/*"],
    }


def test_trailing_comma_strip_leaves_a_quoted_value_alone() -> None:
    cfg = _load("scip_ts_paths")._parse_tsconfig(
        '{"compilerOptions": {"paths": {"@local": ["./file,].ts",],},},}'
    )
    assert cfg is not None
    assert cfg["compilerOptions"]["paths"] == {"@local": ["./file,].ts"]}
