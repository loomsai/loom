"""`loom code backfill`'s cursor batches: about four per worker, 25 to 200 files each,
each with its first index, and the headers `headers_first` put first end their own
batch, so no batch holds both a header and a source."""

from __future__ import annotations

import pytest

from server.cli.code_backfill import _batch_files, _cursor_batches


def _shape(batches: list[tuple[int, list[str]]]) -> list[tuple[int, int]]:
    return [(b, len(chunk)) for b, chunk in batches]


@pytest.mark.parametrize(
    ("files", "workers", "size"),
    [
        (1700, 4, 107),  # four batches per worker
        (1700, 1, 200),  # never more than 200 files
        (50_000, 8, 200),
        (450, 1, 113),
        (1000, 2, 125),
        (300, 8, 25),  # never fewer than 25 files
        (0, 1, 25),
    ],
)
def test_a_run_cuts_about_four_batches_per_worker(files: int, workers: int, size: int) -> None:
    assert _batch_files(files, workers) == size


def test_no_batch_holds_both_a_header_and_a_source() -> None:
    paths = [f"h{i}.h" for i in range(250)] + [f"s{i}.cpp" for i in range(300)]
    batches = _cursor_batches(paths, size=200)
    assert _shape(batches) == [(0, 200), (200, 50), (250, 200), (450, 100)]
    for _b, chunk in batches:
        assert len({p.endswith(".h") for p in chunk}) == 1
    assert [p for _b, chunk in batches for p in chunk] == paths


def test_a_resumed_run_starts_at_its_cursor_wherever_an_earlier_build_cut() -> None:
    paths = [f"h{i}.h" for i in range(250)] + [f"s{i}.cpp" for i in range(300)]
    # 400 is where 200-file batches cut before the boundary was a cut too
    assert _shape(_cursor_batches(paths, 400, size=200)) == [(400, 50), (450, 100)]
    assert _shape(_cursor_batches(paths, 250, size=200)) == [(250, 200), (450, 100)]
    assert _cursor_batches(paths, 550, size=200) == []


@pytest.mark.parametrize("size", [25, 50, 107, 200])
@pytest.mark.parametrize("cursor", [0, 107, 200, 214, 250, 321, 549])
def test_a_run_resumes_at_a_cursor_another_batch_size_wrote(size: int, cursor: int) -> None:
    """The cursor is an index into the paths: a run with another worker count, and so
    another batch size, indexes every path from it once and none before it."""
    paths = [f"h{i}.h" for i in range(250)] + [f"s{i}.cpp" for i in range(300)]
    batches = _cursor_batches(paths, cursor, size=size)
    assert batches[0][0] == cursor
    assert [p for _b, chunk in batches for p in chunk] == paths[cursor:]
    assert all(paths[b : b + len(chunk)] == chunk for b, chunk in batches)
    assert all(len(chunk) <= size for _b, chunk in batches)
    for _b, chunk in batches:
        assert len({p.endswith(".h") for p in chunk}) == 1


def test_a_tree_without_headers_is_cut_every_batch() -> None:
    paths = [f"f{i}.py" for i in range(450)]
    assert _shape(_cursor_batches(paths, size=200)) == [(0, 200), (200, 200), (400, 50)]
    assert _shape(_cursor_batches(paths, size=113)) == [
        (0, 113),
        (113, 113),
        (226, 113),
        (339, 111),
    ]
    assert _shape(_cursor_batches([f"h{i}.h" for i in range(3)], size=25)) == [(0, 3)]
