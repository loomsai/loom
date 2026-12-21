"""`fit_text`: the one explicit cut of a text to an embedder's limit. It keeps a text that
fits, else returns the longest head that holds the truncation mark within the limit by
the embedder's own count, in a bounded number of counts. `longest_fit` is the search it
and the window plan share."""

from __future__ import annotations

from dataclasses import dataclass, field

from server.core.token_counter import _PROBES, TRUNCATION_MARK, fit_text, longest_fit
from tests.unit.embedder_tokens import TokenEmbedder


@dataclass
class _Counter:
    """A counter that records each text it counts."""

    count: object
    model_name: str = "counted"
    max_input_tokens: int | None = None
    counted: list[str] = field(default_factory=list)

    def count_tokens(self, text: str) -> int:
        self.counted.append(text)
        n = self.count(text)  # type: ignore[operator]
        assert isinstance(n, int)
        return n


def _words(n: int) -> str:
    return " ".join(f"w{i}" for i in range(n))


def test_a_text_at_the_limit_is_unchanged() -> None:
    e = TokenEmbedder(limit=64)
    text = _words(62)  # 62 words and 2 special tokens
    assert e.count_tokens(text) == 64
    assert fit_text(text, e, 64) == (text, False)


def test_a_text_one_token_past_the_limit_is_cut_to_fit_with_the_mark() -> None:
    e = TokenEmbedder(limit=64)
    text = _words(63)
    fitted, cut = fit_text(text, e, 64)
    assert cut and fitted.endswith(TRUNCATION_MARK)
    assert text.startswith(fitted.removesuffix(TRUNCATION_MARK))
    assert e.count_tokens(fitted) <= 64


def test_the_cut_is_the_longest_head_that_fits() -> None:
    e = TokenEmbedder(limit=64)
    text = _words(500)
    fitted, cut = fit_text(text, e, 64)
    k = len(fitted) - len(TRUNCATION_MARK)
    assert cut and e.count_tokens(fitted) <= 64
    assert e.count_tokens(text[: k + 1] + TRUNCATION_MARK) > 64


def test_dense_text_counts_each_character() -> None:
    e = TokenEmbedder(limit=64)
    text = "记忆系统保存每个用户的偏好和决定" * 20
    fitted, cut = fit_text(text, e, 64)
    assert cut and e.count_tokens(fitted) <= 64
    # 64 tokens: two special ones, the mark's own, and one per character of the head
    head = fitted.removesuffix(TRUNCATION_MARK)
    assert len(head) == 64 - 2 - (e.count_tokens(TRUNCATION_MARK) - 2)


def test_a_single_long_word_is_cut_by_a_character_count() -> None:
    estimate = _Counter(lambda t: len(t) // 4 + 1)
    text = "x" * 10_000
    fitted, cut = fit_text(text, estimate, 512)
    assert cut and estimate.count_tokens(fitted) <= 512
    assert len(fitted) > 1_900


def test_no_limit_leaves_the_text_unchanged_and_counts_nothing() -> None:
    counter = _Counter(lambda t: len(t))
    assert fit_text("x" * 10_000, counter, None) == ("x" * 10_000, False)
    assert counter.counted == []


def test_a_count_that_is_not_monotone_still_returns_a_head_that_fits() -> None:
    """Adding a character can merge two subwords into one token: the count of a longer
    head can be lower. Only a head whose own count fits is returned."""

    def bumpy(text: str) -> int:
        n = len(text) // 3
        return n - 5 if len(text) % 7 == 0 else n

    counter = _Counter(bumpy)
    for size in (500, 501, 2_003, 9_999):
        fitted, cut = fit_text("y" * size, counter, 100)
        assert cut and bumpy(fitted) <= 100 and fitted.endswith(TRUNCATION_MARK)


def test_a_cut_counts_at_most_the_probe_bound() -> None:
    counter = _Counter(lambda t: len(t.split()) + 2)
    fitted, cut = fit_text(_words(200_000), counter, 512)
    assert len(counter.counted) <= _PROBES
    assert cut and counter.count_tokens(fitted) <= 512


def test_a_limit_below_the_mark_returns_an_empty_text() -> None:
    e = TokenEmbedder(limit=3)
    assert fit_text(_words(10), e, 3) == ("", True)


def test_the_search_answers_the_largest_proven_fit_and_spends_no_more_probes() -> None:
    asked: list[int] = []

    def fits(k: int) -> bool:
        asked.append(k)
        return k <= 700

    assert longest_fit(fits, 0, 10_000, 50) == 700
    asked.clear()
    assert longest_fit(fits, 0, 10_000, 9_000, probes=5) <= 700 and len(asked) == 5
    # Nothing between the bounds proven: the known fit stands.
    assert longest_fit(lambda k: False, 3, 10, 6) == 3
    assert longest_fit(fits, 3, 4, 100) == 3


def test_the_search_takes_only_an_end_a_count_proved() -> None:
    """Counts that are not monotone: a longer end can fit where a shorter one does not;
    the answer is always one `fits` said yes to."""
    proven: set[int] = set()

    def fits(k: int) -> bool:
        ok = k <= 300 or k % 97 == 0
        if ok:
            proven.add(k)
        return ok

    got = longest_fit(fits, 0, 2_000, 1_000)
    assert got in proven
