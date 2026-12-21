"""A backfill that writes the first watermark moves a `queued` entry on.

`code.repo.add` sets the stage `queued` and the worker's first-build slices move it. A
namespace a backfill indexed first has a watermark, so no slice runs and
`maybe_finish_embedding` ignores `queued`: the backfill writes the stage itself, by the
rule the slices end on. A configured entry in `cloning` has the same history and takes the
same rule; an entry in any other stage keeps the stage its writer set.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.domain.index.state import STAGE_KEY
from tests.unit.test_cli_backfill_second_pass import _backfill, _harness


def _coverage(store: Any, embeddable: int, embedded: int) -> None:
    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        return embeddable, embedded

    store.chunk_embed_coverage = _embed_coverage


def test_a_queued_entry_leaves_queued_when_the_backfill_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "ready"


def test_a_queued_entry_with_vectors_missing_goes_to_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=0)
    assert _backfill() == 0
    assert store.state[STAGE_KEY] == "embedding"


@pytest.mark.parametrize("stage", ["indexing", "ready", "error", "failed", ""])
def test_an_entry_in_another_stage_is_not_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, stage: str
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    if stage:
        store.state[STAGE_KEY] = stage
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state.get(STAGE_KEY, "") == stage


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_configured_entry_stuck_in_cloning_moves_on_when_the_backfill_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """The first index of a configured entry came from a backfill, so no worker pass
    clones or builds it, and nothing else moves it out of `cloning`."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_backfill_rerun_moves_a_configured_entry_with_a_watermark_out_of_cloning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """An earlier run wrote the watermark and left `cloning`: the rerun settles the stage."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def test_a_registry_entry_in_cloning_is_left_to_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker clones and builds a registry entry's first index, and its `cloning`
    stage is the clone in progress."""
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    registry = repo_config(org="acme", namespace="code-x", git_dir=str(tmp_path), source="registry")
    monkeypatch.setattr("server.cli.code_backfill._repo_cfg", lambda _a: registry)
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state[STAGE_KEY] == "cloning"


@pytest.mark.parametrize(
    "run",
    [{"paths_file": "repair.txt"}, {"embedding_model_suffix": "-twin"}],
    ids=["repair", "twin"],
)
def test_a_run_that_writes_no_watermark_leaves_queued_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, run: dict[str, Any]
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    if "paths_file" in run:
        (tmp_path / "repair.txt").write_text("a.py\n")
        run = {"paths_file": str(tmp_path / "repair.txt")}
    assert _backfill(**run) == 0
    assert store.state[STAGE_KEY] == "queued"


def _sample_of_two_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkout holds a.py and b.py; `--limit` cuts the listing as the real one does."""
    from server.cli import code_backfill

    async def _paths(_cfg: Any, args: Any, _head: str) -> tuple[list[str], list[str] | None]:
        paths = ["a.py", "b.py"]
        return (paths[: args.limit], None) if args.limit else (paths, list(paths))

    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)


def test_a_limited_first_backfill_writes_no_watermark_and_leaves_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state[STAGE_KEY] = "queued"
    # the one indexed file has no embeddable chunk: coverage reads as complete
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert plan["batches"] == ["a.py"]
    assert not store.state.get("git_head")
    assert store.state[STAGE_KEY] == "queued"


def test_a_limited_backfill_of_an_indexed_entry_keeps_its_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "queued"


def test_the_coverage_is_read_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.core.ch import sequential_reads_active

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    seen: list[bool] = []

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        seen.append(sequential_reads_active())
        return 10, 10

    store.chunk_embed_coverage = _embed_coverage
    assert _backfill() == 0
    assert seen == [True]


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_worker_pass_finishes_the_embedding_stage_a_failed_coverage_read_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    from server.code.app.index.bootstrap import maybe_finish_embedding
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    reads = 0

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("replica unavailable")
        return 10, embedded

    store.chunk_embed_coverage = _embed_coverage
    with pytest.raises(RuntimeError, match="replica unavailable"):
        _backfill()
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "embedding"

    cfg = repo_config(org="acme", namespace="code-x", git_dir="/nowhere.git", path_prefixes=())
    assert asyncio.run(maybe_finish_embedding(cfg, store)) == stage
    assert store.state[STAGE_KEY] == stage


def _lagging_replica(store: Any, embeddable: int, embedded: int) -> None:
    """An ordinary read answers from a replica that has not seen the chunks yet and finds
    none; a sequential read finds them all."""

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        from server.core.ch import sequential_reads_active

        return (embeddable, embedded) if sequential_reads_active() else (0, 0)

    store.chunk_embed_coverage = _embed_coverage


def test_a_worker_pass_reads_the_coverage_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A failed coverage read after a full backfill leaves `embedding`; the worker pass
    that recovers it must not take a lagging replica's empty answer for full coverage."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    store.state["git_head"] = "f" * 40
    _lagging_replica(store, embeddable=10, embedded=0)
    assert _worker_pass(store) == "embedding"
    assert store.state[STAGE_KEY] == "embedding"


def test_a_worker_pass_still_finishes_the_stage_when_the_vectors_are_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    store.state["git_head"] = "f" * 40
    _lagging_replica(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == "ready"
    assert store.state[STAGE_KEY] == "ready"


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_backfill_rerun_settles_an_entry_already_in_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """The run before it wrote `embedding` and the watermark, then lost the coverage read:
    the stage is no longer `queued`, and the rerun settles it all the same."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    _lagging_replica(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def _lagging_stage(store: Any) -> None:
    """An ordinary read answers from a replica that has not seen the stage row yet and
    finds no stage; a sequential read finds it."""
    read = store.get_state

    async def _get_state(org: str, ns: str, key: str) -> str:
        from server.core.ch import sequential_reads_active

        if key == STAGE_KEY and not sequential_reads_active():
            return ""
        return str(await read(org, ns, key))

    store.get_state = _get_state


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_full_backfill_moves_a_queued_entry_a_lagging_replica_hides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """Another replica just wrote `queued`. A run that took the lagging answer for no
    stage would write the watermark and leave `queued`, which no pass moves on."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _lagging_stage(store)
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def test_a_limited_backfill_does_not_settle_an_entry_in_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "embedding"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill(limit=1) == 0
    assert store.state[STAGE_KEY] == "embedding"


def _worker_pass(store: Any) -> str:
    from server.code.app.index.bootstrap import maybe_finish_embedding
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(org="acme", namespace="code-x", git_dir="/nowhere.git", path_prefixes=())
    return asyncio.run(maybe_finish_embedding(cfg, store))


def test_a_worker_pass_does_not_certify_a_sample_an_older_build_left_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """An older build's `--limit 1` run wrote `git_head` and left the stage `queued`. The
    checkout holds two files and only the first is indexed and embedded, so the coverage
    of the rows that exist reads as full: the worker must not call that `ready`."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    store.state["git_head"] = "f" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == ""
    assert store.state[STAGE_KEY] == "queued"


def test_a_full_backfill_settles_the_entry_an_older_sample_left_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == ""
    assert store.state[STAGE_KEY] == "queued"
    assert _backfill() == 0
    assert plan["batches"] == ["a.py"]  # one batch holds both files
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "ready"


def test_a_full_backfill_publishes_the_stage_before_the_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    seen: list[str] = []
    write = store.set_state

    async def _set_state(org: str, ns: str, key: str, value: str, **k: Any) -> None:
        if key == "git_head":
            seen.append(store.state.get(STAGE_KEY, ""))
        await write(org, ns, key, value, **k)

    store.set_state = _set_state
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert seen == ["embedding"]
