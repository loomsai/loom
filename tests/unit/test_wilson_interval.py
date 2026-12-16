"""The Wilson interval of a rate and the tracker's lower bound are one computation."""

from __future__ import annotations

from server.tracker.domain.test_signal import wilson_interval, wilson_lower


def test_the_lower_bound_is_the_intervals_low() -> None:
    """Fails when `wilson_lower` and the low of `wilson_interval` disagree, or when
    nothing ran and the bound is not 0.0."""
    for k, n in ((0, 1), (1, 1), (8, 10), (0, 5), (5, 5), (3, 7), (120, 4000), (1, 2)):
        interval = wilson_interval(k, n)
        assert interval is not None
        low, high = interval
        assert wilson_lower(k, n) == low
        assert 0.0 <= low <= k / n <= high <= 1.0
    assert wilson_interval(0, 0) is None and wilson_interval(0, -1) is None
    assert wilson_lower(0, 0) == 0.0
    # Another level is another interval, and the bound follows it.
    narrower = wilson_interval(8, 10, z=1.0)
    assert narrower is not None
    assert wilson_lower(8, 10, z=1.0) == narrower[0] > wilson_lower(8, 10)


def test_the_interval_is_pinned() -> None:
    assert wilson_interval(8, 10) == (0.4902, 0.9433)
    assert wilson_interval(1, 1) == (0.2065, 1.0)
    assert wilson_interval(0, 5) == (0.0, 0.4345)
