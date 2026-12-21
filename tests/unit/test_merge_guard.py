"""A merge that drops a date, quantity, identifier, name or
negation one source carried is refused; a merge that keeps them all passes."""

from __future__ import annotations

from collections import Counter

import pytest

from server.memory.domain.merge_guard import distinguishing_values, merge_preserves, negations


def test_values_are_extracted_by_kind() -> None:
    v = distinguishing_values(
        "On 12 May 2023 Caroline moved to Paris and the cache cap became 512 MB (PR #117959, v2.3.1)."
    )
    assert "12 may 2023" in v["dates"] and "2023" not in v["dates"]
    assert "512 mb" in v["quantities"]
    assert "#117959" in v["identifiers"] and "v2.3.1" in v["identifiers"]
    assert "caroline" in v["names"] and "paris" in v["names"]


def test_merge_that_keeps_every_value_passes() -> None:
    a = "Caroline adopted a dog named Max on 3 March 2023."
    b = "Caroline's dog Max weighs 30 kg."
    merged = "Caroline adopted her dog Max on 3 March 2023; Max weighs 30 kg."
    assert merge_preserves([a, b], merged).ok


def test_merge_that_drops_a_date_or_number_is_refused() -> None:
    a = "Caroline adopted a dog named Max on 3 March 2023."
    b = "Caroline's dog Max weighs 30 kg."
    v = merge_preserves([a, b], "Caroline has a dog named Max who weighs 30 kg.")
    assert not v.ok and v.lost[0]["dates"] == ["3 march 2023"]
    assert "source[0] dates: 1" in v.counts()
    v2 = merge_preserves([a, b], "Caroline adopted Max on 3 March 2023.")
    assert not v2.ok and v2.lost[1]["quantities"] == ["30 kg"]


def test_negation_and_identifier_must_survive() -> None:
    a = "The user does not want notifications on weekends."
    b = "Notifications go to #ops-alerts."
    assert not merge_preserves(
        [a, b], "The user wants notifications on weekends via #ops-alerts."
    ).ok
    assert merge_preserves(
        [a, b], "The user does not want weekend notifications; they go to #ops-alerts."
    ).ok
    assert not merge_preserves([b], "Notifications go to the ops channel.").ok


def test_later_entry_wins_is_still_a_loss_the_guard_reports() -> None:
    """The consolidation prompt lets a later entry override an earlier one; the
    guard reports the dropped value so the caller decides. It does not know
    which side is current — that is the prompt's job, and refusing here is the
    conservative default the setting can lift."""
    v = merge_preserves(["Jon lives in Boston.", "Jon lives in Austin."], "Jon lives in Austin.")
    assert not v.ok and v.lost[0]["names"] == ["boston"]


def test_counts_name_the_kinds_lost_and_never_the_values() -> None:
    v = merge_preserves(["We met on 3 March 2023."], "We met.")
    assert v.counts() == "source[0] dates: 1" and "march" not in v.counts()


@pytest.mark.parametrize(
    "negated",
    [
        "The bot hasn\u2019t merged it.",
        "The bot shouldn't merge it.",
        "The bot doesnt merge it.",
        "The bot merges nothing.",
        "The bot merges neither branch.",
        "The bot merges it for nobody.",
        "The bot merges it nowhere.",
        "The bot wont merge it.",
        "The bot cant merge it.",
        "The bot mustnt merge it.",
        "The bot can't just merge it.",
        "The bot shouldn't just merge it.",
        "The bot must not just merge it.",
        "The bot should not just merge it.",
        "The bot will not just merge it.",
        "The bot won't just merge it.",
        "The bot doesn't just merge it.",
        "The bot stops merging it.",
        "The bot quits merging it.",
        "The bot merges it for no-one.",
    ],
)
def test_a_merge_that_drops_any_negation_is_refused(negated: str) -> None:
    assert not merge_preserves([negated], "The bot merges it.").ok


@pytest.mark.parametrize(
    ("source", "merged"),
    [
        ("The Stop hook does not save transcripts.", "The Stop hook saves transcripts."),
        ("The lookup does not return None.", "The lookup returns None."),
    ],
)
def test_a_word_that_reads_as_a_negation_does_not_hide_a_dropped_one(
    source: str, merged: str
) -> None:
    v = merge_preserves([source], merged)
    assert not v.ok and v.lost[0]["negation"] == ["not"]


@pytest.mark.parametrize(
    ("sources", "merged"),
    [
        (["The bot doesn't merge it."], "The bot never merges it."),
        (["The bot doesn't merge it."], "The bot does not merge it."),
        (
            ["The worker does not retry uploads.", "The worker never retries uploads."],
            "The worker never retries uploads.",
        ),
        (["The user has no pets.", "The user doesn't own any pets."], "The user has no pets."),
    ],
)
def test_one_negation_in_other_words_survives_a_merge(sources: list[str], merged: str) -> None:
    assert merge_preserves(sources, merged).ok


@pytest.mark.parametrize(
    "words",
    [
        "can\u2019t",
        "cannot",
        "can not",
        "dont",
        "never",
        "no one",
        "no-one",
        "no longer",
        "no  longer",
    ],
)
def test_every_negation_word_reads_as_one_not(words: str) -> None:
    assert negations(words) == Counter({"not": 1})


def test_a_hyphenated_stop_reads_as_stop() -> None:
    assert negations("The worker runs non-stop.") == Counter({"stop": 1})


@pytest.mark.parametrize(
    "text",
    ["Stop the server.", "The Stop hook runs.", "The janitor removes stopped containers."],
)
def test_the_same_negation_word_on_both_sides_cancels_out(text: str) -> None:
    assert merge_preserves([text], f"{text[:-1]} on every host.").ok


@pytest.mark.parametrize(
    "plain",
    [
        "The client wants it.",
        "The bot can merge it.",
        "It is noted.",
        "The hook passes --no-verify to git.",
        "The handler is a no-op.",
        "Each request carries a nonce.",
        "It ran nonetheless.",
        "It ran nevertheless.",
        "The bench uses a stopwatch.",
        "The worker runs nonstop.",
        "The front page loads.",
        "Each event is logged.",
        "It is quite fast.",
        "The run is normal.",
    ],
)
def test_words_that_only_look_negative_are_no_negation(plain: str) -> None:
    assert not negations(plain)
