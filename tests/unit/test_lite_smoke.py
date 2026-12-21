"""The packaged Lite smoke exercise requires both a search hit and a ready document,
and returns the ingestion's id for the restored copy to look up. Its ephemeral pair
requires each instance to hold its own memory alone and to leave no directory."""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.gates import lite_smoke


@pytest.mark.parametrize(
    ("hit", "state", "failure"),
    [
        ("deploy_window", "ready", ""),
        ("other_memory", "ready", "other_memory"),
        ("deploy_window", "failed", "failed"),
    ],
)
async def test_lite_smoke_requires_the_written_memory_and_ingested_document(
    monkeypatch: pytest.MonkeyPatch, hit: str, state: str, failure: str
) -> None:
    ingest_file = AsyncMock(return_value={"state": state, "ingestion_id": "ingestion-1"})

    @asynccontextmanager
    async def agent(**kwargs):
        yield SimpleNamespace(
            memory=SimpleNamespace(
                set=AsyncMock(),
                search=AsyncMock(return_value=[SimpleNamespace(memory_key=hit)]),
            ),
            knowledge=SimpleNamespace(ingest_file=ingest_file),
        )

    monkeypatch.setattr(lite_smoke, "Agent", agent)
    expected = pytest.raises(AssertionError, match=failure) if failure else nullcontext()
    with expected:
        ingestion_id = await lite_smoke.exercise("http://127.0.0.1:1")
    if not failure:
        assert ingestion_id == "ingestion-1"
    if hit == "deploy_window":
        ingest_file.assert_awaited_once_with(lite_smoke.DOCUMENT, timeout_s=300)
    else:
        ingest_file.assert_not_awaited()


@pytest.fixture(autouse=True)
def _temporary_files_under_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The ephemeral pair runs under a directory it makes in the system's temporary one."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def _pair(
    monkeypatch: pytest.MonkeyPatch, *, leaks: bool, leftover: str = "", sdk_leftover: bool = False
) -> list[dict[str, str]]:
    """Run `ephemeral_pair` over two fake Lites, each a store of its own unless one
    `leaks` into the other, that leave `leftover` under their temporary directory, or
    whose start leaves the directory the SDK made in this process (`sdk_leftover`); what
    each start saw of the environment and of this process's temporary directory."""
    stores: dict[str, dict[str, str]] = {}
    seen: list[dict[str, str]] = []

    @contextmanager
    def ephemeral() -> Iterator[str]:
        url = f"http://127.0.0.1:{7801 + len(stores)}"
        stores[url] = next(iter(stores.values())) if leaks and stores else {}
        seen.append({k: os.environ.get(k, "") for k in ("HOME", "TMPDIR", _MODELS)})
        seen[-1]["tempdir"] = tempfile.gettempdir()
        if sdk_leftover:
            tempfile.mkdtemp(prefix="loom-lite-sdk-")
        try:
            yield url
        finally:
            if leftover:
                Path(os.environ["TMPDIR"], leftover).mkdir(exist_ok=True)

    @asynccontextmanager
    async def agent(*, base_url: str, **kwargs):
        store = stores[base_url]

        async def search(query: str) -> list[SimpleNamespace]:
            return [SimpleNamespace(memory_key=key) for key in store]

        yield SimpleNamespace(
            memory=SimpleNamespace(set=AsyncMock(side_effect=store.__setitem__), search=search)
        )

    monkeypatch.setattr(lite_smoke.lite, "ephemeral", ephemeral)
    monkeypatch.setattr(lite_smoke, "Agent", agent)
    lite_smoke.ephemeral_pair()
    return seen


_MODELS = "LOOM_LOCAL_EMBEDDING_MODEL_DIR"


def test_the_ephemeral_pair_runs_under_its_own_home_and_restores_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # the home directory on Windows
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    monkeypatch.delenv(_MODELS, raising=False)
    own_tempdir = tempfile.gettempdir()
    first, second = _pair(monkeypatch, leaks=False)
    assert first == second and first["TMPDIR"] not in ("", str(tmp_path / "t"))
    # What the SDK makes in this process goes where the Lites' own directories go.
    assert first["tempdir"] == first["TMPDIR"] and tempfile.gettempdir() == own_tempdir
    # The model the first start fetched is read from the real home, not fetched again.
    assert first[_MODELS] == str(tmp_path / ".loom" / "models")
    if sys.platform != "win32":
        assert Path(first["HOME"]).parent == Path(first["TMPDIR"]).parent != tmp_path
    assert (os.environ["HOME"], os.environ["TMPDIR"]) == (str(tmp_path), str(tmp_path / "t"))
    assert _MODELS not in os.environ and not Path(first["TMPDIR"]).exists()


def test_the_ephemeral_pair_fails_when_one_instance_holds_the_others_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match="orchard_rule"):
        _pair(monkeypatch, leaks=True)


def test_the_ephemeral_pair_fails_when_a_directory_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match=r"left \['tmp/loom-lite-left'\]"):
        _pair(monkeypatch, leaks=False, leftover="loom-lite-left")


def test_the_ephemeral_pair_fails_when_the_sdk_leaves_its_own_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match=r"left \['tmp/loom-lite-sdk-"):
        _pair(monkeypatch, leaks=False, sdk_leftover=True)
