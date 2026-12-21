"""The window settings: one per content class, bounded by the serving embedder's input
limit less a margin. A value past the bound is refused when it is set and used at the
bound when it was stored before the embedder changed, with a warning at startup."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.app import window_settings
from server.knowledge.domain.chunking import TextShape
from server.knowledge.domain.content_class import CONTENT_CLASSES
from server.settings import Settings, settings
from tests.unit.embedder_tokens import TokenEmbedder


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> TokenEmbedder:
    """The serving embedder: a 512-token limit, so a window holds at most 460."""
    e = TokenEmbedder(limit=512)
    monkeypatch.setattr(window_settings, "get_embedder", lambda: e)
    return e


def test_the_settings_are_the_window_fields_one_per_class() -> None:
    fields = {n for n in Settings.model_fields if n.startswith("knowledge_window_tokens_")}
    assert set(window_settings.WINDOW_SETTINGS) == set(window_settings.window_values()) == fields
    assert {window_settings.setting_name(cls) for cls in CONTENT_CLASSES} == fields
    assert all(
        window_settings.setting_name(cls) == name
        for name, cls in window_settings.WINDOW_SETTINGS.items()
    )


def test_each_class_reads_its_own_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "knowledge_window_tokens_prose": 100,
        "knowledge_window_tokens_code": 101,
        "knowledge_window_tokens_tables": 102,
        "knowledge_window_tokens_chat": 103,
        "knowledge_window_tokens_transcript": 104,
        "knowledge_window_tokens_cjk": 105,
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    assert window_settings.window_values() == values
    for cls in CONTENT_CLASSES:
        assert window_settings.window_setting(cls) == values[window_settings.setting_name(cls)]


def test_the_bound_is_the_limit_less_the_margin() -> None:
    assert window_settings.bound(TokenEmbedder(limit=512)) == 460
    assert window_settings.bound(TokenEmbedder(limit=8191)) == 7371
    # A limit of 0 states none.
    assert window_settings.bound(TokenEmbedder(limit=0)) is None


def test_a_setting_past_the_bound_is_used_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 900)
    budgets = window_settings.window_budgets(TokenEmbedder(limit=512))
    assert budgets["prose"] == 460 and set(budgets) == set(CONTENT_CLASSES)
    assert window_settings.window_budgets(TokenEmbedder(limit=0))["prose"] == 900
    # A bound under the smallest window still leaves a window to cut.
    assert window_settings.window_budgets(TokenEmbedder(limit=30))["prose"] == 32


def test_a_window_spec_takes_the_class_budget_share_and_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_window_tokens_code", 300)
    monkeypatch.setattr(settings, "knowledge_window_stride_share", 0.9)
    counter = TokenEmbedder(limit=512)
    shape = TextShape(title="Inventory", description="The model", name="src/inventory.py")
    spec = window_settings.window_spec("def f():\n    return 1\n", shape, counter)
    assert (spec.content_class, spec.budget_tokens, spec.stride_share) == ("code", 300, 0.9)
    assert (spec.title, spec.description, spec.counter) == ("Inventory", "The model", counter)


def test_a_stored_document_is_windowed_by_the_original_it_stores() -> None:
    row = {
        "source_uri": "docs/orders",
        "title": "Orders",
        "description": "Weekly",
        "blob_content_type": "text/csv",
        "original_filename": "orders.csv",
        "metadata": '{"source_kind": "slack"}',
    }
    assert window_settings.stored_shape(row) == TextShape(
        title="Orders", description="Weekly", mime_type="text/csv", name="orders.csv", kind="chat"
    )
    bare = {"source_uri": "docs/orders", "original_filename": "", "metadata": ""}
    assert window_settings.stored_shape(bare) == TextShape(name="docs/orders")


def test_a_value_past_the_bound_is_refused_naming_the_embedder_and_both_numbers(
    embedder: TokenEmbedder,
) -> None:
    with pytest.raises(ValidationError) as e:
        window_settings.refuse_past_limit("knowledge_window_tokens_prose", 500)
    assert e.value.extra == {
        "reason": "past_embedder_limit",
        "setting": "knowledge_window_tokens_prose",
        "limit": 460,
        "embedder": "token-test-embedder",
    }
    assert "token-test-embedder" in e.value.message
    assert "512" in e.value.message and "460" in e.value.message


def test_a_value_at_the_bound_or_with_no_limit_is_taken(
    embedder: TokenEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    window_settings.refuse_past_limit("knowledge_window_tokens_prose", 460)
    monkeypatch.setattr(window_settings, "get_embedder", lambda: TokenEmbedder(limit=0))
    window_settings.refuse_past_limit("knowledge_window_tokens_prose", 100_000)


def test_an_embedder_that_cannot_be_built_refuses_the_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> Any:
        raise RuntimeError("no such model")

    monkeypatch.setattr(window_settings, "get_embedder", broken)
    with pytest.raises(ValidationError) as e:
        window_settings.refuse_past_limit("knowledge_window_tokens_cjk", 200)
    assert e.value.extra == {
        "reason": "embedder_unavailable",
        "setting": "knowledge_window_tokens_cjk",
    }
    assert "could not be built" in e.value.message


def test_startup_warns_once_per_setting_past_the_bound(
    embedder: TokenEmbedder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "knowledge_window_tokens_prose", 500)
    monkeypatch.setattr(settings, "knowledge_window_tokens_tables", 461)
    with caplog.at_level(logging.WARNING, logger=window_settings.log.name):
        warnings = window_settings.warn_past_limit()
    assert len(warnings) == 2 and [r.getMessage() for r in caplog.records] == warnings
    assert warnings[0].startswith("knowledge window setting knowledge_window_tokens_prose=500")
    assert "knowledge_window_tokens_tables=461" in warnings[1]
    assert all(w.endswith("windows of that class use 460") for w in warnings)
    # The defaults (400) pass a 256-token embedder's bound of 230 too, unwarned: only
    # the two values someone set warn.
    monkeypatch.setattr(window_settings, "get_embedder", lambda: TokenEmbedder(limit=256))
    warnings = window_settings.warn_past_limit()
    assert [w.split("=")[0] for w in warnings] == [
        "knowledge window setting knowledge_window_tokens_prose",
        "knowledge window setting knowledge_window_tokens_tables",
    ]
    monkeypatch.setattr(window_settings, "get_embedder", lambda: TokenEmbedder(limit=0))
    assert window_settings.warn_past_limit() == []


async def test_settings_set_refuses_before_anything_is_stored_or_audited(
    embedder: TokenEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import settings_overrides
    from server.insights.app import settings_changes

    calls: list[str] = []

    async def stored(*a: Any, **k: Any) -> Any:
        calls.append("stored")
        return None, {"value": a[1]}

    async def audited(*a: Any, **k: Any) -> None:
        calls.append("audited")

    async def no_advice(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(settings_overrides, "change", stored)
    monkeypatch.setattr(settings_changes.audit, "emit", audited)
    monkeypatch.setattr("server.knowledge.app.copy_bounds.advise", no_advice)
    with pytest.raises(ValidationError) as e:
        await settings_changes.change("knowledge_window_tokens_prose", 500, actor="admin")
    assert e.value.extra["reason"] == "past_embedder_limit" and calls == []
    # A value the field itself refuses is refused as before.
    with pytest.raises(ValidationError, match="knowledge_window_tokens_prose"):
        await settings_changes.change("knowledge_window_tokens_prose", 8, actor="admin")
    assert calls == []
    await settings_changes.change("knowledge_window_tokens_prose", 460, actor="admin")
    assert calls == ["stored", "audited"]
    # Clearing an override needs no check: the value in force falls back to the default.
    await settings_changes.change("knowledge_window_tokens_prose", clear=True, actor="admin")
    assert calls == ["stored", "audited"] * 2
