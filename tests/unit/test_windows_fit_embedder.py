"""Every window a document write or an ingest makes fits the serving embedder's limit by
the embedder's own count, its context included: none is cut or refused when it is
embedded, whatever the content class and whatever the window settings say.

The local models' cases (`local_model`) count with the local embedder of each model, by
its own tokenizer: they skip where the local embedder's libraries or a model's pinned
tokenizer files are absent, and fail instead under LOOM_TEST_REQUIRE_LOCAL_MODEL=1 (CI's
local-model job, which fetches them)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest

from loom_extractor import extract
from server.core.token_counter import TokenCounter
from server.embedding import _provider, local_models
from server.embedding.local import LocalEmbedder
from server.knowledge.app import window_settings, writes
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain.chunking import TextShape, embedding_text
from server.knowledge.domain.content_class import CONTENT_CLASSES
from server.knowledge.domain.extract import parse_artifact, structural
from tests.unit.embedder_tokens import TokenEmbedder, count_embed_inputs, set_windows

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "windows"
# fixture -> (the shape it is written with, the class it takes)
SHAPES: dict[str, tuple[TextShape, str]] = {
    "prose.md": (TextShape(title="Reading room", name="guide.md"), "prose"),
    "code.py.txt": (TextShape(title="Inventory", name="src/inventory.py"), "code"),
    "rows.json": (TextShape(title="Orders", name="orders.json"), "tables"),
    "rows.csv": (TextShape(title="Orders", name="orders.csv"), "tables"),
    "thread.md": (TextShape(title="Printers", kind="chat"), "chat"),
    "meeting.md": (TextShape(title="Weekly review", kind="meeting"), "transcript"),
    "cjk.md": (TextShape(title="阅览室", name="guide.md"), "cjk"),
    "mixed.md": (TextShape(title="Parts", name="parts.md"), "tables"),
}


class _Counter:
    def __init__(self, model_name: str, limit: int, count: Callable[[str], int]) -> None:
        self.model_name = model_name
        self.max_input_tokens = limit
        self._count = count

    def count_tokens(self, text: str) -> int:
        return self._count(text)


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _assert_fits(chunks: list[Any], counter: TokenCounter, most: int) -> None:
    for c in chunks:
        tokens = counter.count_tokens(embedding_text(c.context, c.text))
        assert tokens == c.tokens and tokens <= most, (c.idx, tokens, most)


def test_the_fixtures_cover_every_class() -> None:
    texts = [p.name for p in FIXTURES.iterdir() if not p.name.endswith(".turns.json")]
    assert sorted(texts) == sorted(SHAPES)
    assert {cls for _, cls in SHAPES.values()} == set(CONTENT_CLASSES)


@pytest.mark.parametrize("name", sorted(SHAPES))
async def test_a_text_write_embeds_every_window_whole_under_a_small_limit(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 64-token limit bounds a window at 57; the defaults, 400, are past it and are used
    at the bound. The embedder refuses an input past its limit, and nothing is cut."""
    embedder = TokenEmbedder(limit=64)
    monkeypatch.setattr(writes, "get_embedder", lambda: embedder)
    seen = count_embed_inputs(monkeypatch)
    shape, cls = SHAPES[name]
    chunks = await writes.plan_text(_text(name), shape=shape)
    assert len(chunks) > 1 and {c.content_class for c in chunks} == {cls}
    _assert_fits(chunks, embedder, 57)
    embedded = await writes._embedded(
        embedder,
        chunks,
        org="o",
        namespace="n",
        source_uris=[],
        copies_of=[],
        path="upsert",
        reuse=False,
    )
    assert len(embedded.vectors) == len(chunks)
    # One call, each distinct input once.
    assert embedder.calls == [list(dict.fromkeys(writes.embedding_texts(chunks)))]
    assert seen == {"cut": [], "refused": []}


@pytest.mark.parametrize("name", ["prose.md", "rows.csv", "code.py.txt", "mixed.md"])
def test_an_ingested_file_packs_its_blocks_within_the_limit(name: str) -> None:
    embedder = TokenEmbedder(limit=64)
    shape, _ = SHAPES[name]
    filename = shape.name or name
    a = extract(_text(name).encode(), filename)
    parsed = parse_artifact(a.to_json(), fmt=a.format, max_bytes=1 << 24)
    spec = window_settings.window_spec(render_text(parsed).content, shape, embedder)
    assert spec.budget_tokens == 57
    chunks = structural.chunk_artifact(parsed, spec=spec)
    assert len(chunks) > 1
    for c in chunks:
        tokens = embedder.count_tokens(embedding_text(c.context, c.text))
        assert tokens == c.tokens and tokens <= 57, (c.text[:40], tokens)


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_a_hosted_embedder_s_windows_stay_under_its_limit(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hosted embedder with a 512-token limit, counted as Loom counts a hosted model's
    input: the default windows, 400 tokens, are under its bound of 460."""
    hosted = _Counter("hosted-test", 512, _provider.count_tokens)
    shape, _ = SHAPES[name]
    chunks = writes.chunk_text(_text(name) * 3, shape=shape, counter=hosted)
    _assert_fits(chunks, hosted, 400)


def test_settings_past_the_bound_cut_no_window_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_windows(monkeypatch, 5_000, 1.0)
    embedder = TokenEmbedder(limit=128)
    chunks = writes.chunk_text(_text("prose.md") * 4, counter=embedder)
    assert max(c.tokens for c in chunks) <= window_settings.bound(embedder) == 115


def _absent(why: str) -> NoReturn:
    if os.environ.get("LOOM_TEST_REQUIRE_LOCAL_MODEL") == "1":
        pytest.fail(why)
    pytest.skip(why)


def _local_embedder(alias: str) -> TokenCounter:
    """The local embedder of model `alias`, whose count is its tokenizer's. The test never
    fetches the files (`_absent` when they are not on this machine), and the files found
    are checked against their pins when the tokenizer loads."""
    try:
        embedder = LocalEmbedder(f"local:{alias}")
    except ImportError:
        _absent("the local embedder's libraries are not installed (the local-embedder extra)")
    where = local_models.pinned_dir(alias)
    if not all((where / f).exists() for f in local_models.TOKENIZER_FILES):
        _absent(f"the tokenizer files of local:{alias} are not in {where}")
    return embedder


@pytest.mark.local_model
@pytest.mark.parametrize("alias", sorted(local_models.PINNED))
@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_local_models_windows_fit_their_own_tokenizers(name: str, alias: str) -> None:
    counter = _local_embedder(alias)
    most = window_settings.bound(counter)
    assert most is not None
    shape, _ = SHAPES[name]
    chunks = writes.chunk_text(_text(name) * 3, shape=shape, counter=counter)
    _assert_fits(chunks, counter, most)
