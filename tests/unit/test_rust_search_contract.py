"""Keep the generated Rust search hit aligned with the server's wire fields."""

import re
from pathlib import Path

import scripts.codegen.rust_schema_fixtures as fixtures
import scripts.codegen.sdk_rust_gen as gen

ROOT = Path(__file__).resolve().parents[2]


def test_rust_search_hit_covers_server_wire_fields() -> None:
    from server.memory.api.models_search import _MemorySearchHit

    # Its own fields and those it inherits (a decision's trust fields).
    expected = set(_MemorySearchHit.model_fields)
    source = (ROOT / "sdk/rust/src/wire_models.rs").read_text()
    hit = source.split("pub struct MemorySearchHit {", 1)[1].split("\n}", 1)[0]
    actual = set(re.findall(r"pub (\w+):", hit))
    assert actual == expected, f"missing={expected - actual}, extra={actual - expected}"


def test_selected_contracts_and_default_fixtures_are_generated_without_a_toolchain(
    monkeypatch,
) -> None:
    monkeypatch.setattr(gen, "rustfmt", lambda text: text)
    monkeypatch.setattr(fixtures, "rustfmt", lambda text: text)
    source = gen.build(gen.CONVENIENCE_OPS)
    assert all(f'client.call("{op}"' in source for op in gen.CONVENIENCE_OPS)
    fixture = fixtures.build_fixture()
    assert "pub flag: Option<bool>" in fixture
    assert 'serde_json::from_str("false")' in fixture
    assert "DefaultsLabel::Empty" in fixture


def test_unified_search_sections_keep_rust_map_access(monkeypatch) -> None:
    monkeypatch.setattr(gen, "rustfmt", lambda text: text)
    source = gen.build(("search.query",))
    for section in ("memory", "knowledge"):
        assert f"pub {section}: std::collections::HashMap<String, Value>" in source
