"""Check flags on a meeting decision's words (R-T13): numbers, names, glossary terms and
words close to a glossary term, found deterministically and capped by priority.

These fail when a number form, a speaker's name or a typed entity goes unmarked, when an
inflection of a glossary term or a common word reads as a mishearing of it, when the cap
keeps near-terms over numbers, or when a flag in a later quote takes another turn's time.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from server.memory.domain.check_flags import check_flags, entity_candidates, inflected
from server.memory.domain.lineage import FLAGS_MAX, CheckFlag, Quote

SAID = datetime(2026, 11, 3, 14, 12, tzinfo=UTC)


def quote(text: str, *, turn: int = 4, offset_ms: int = 754_000, speaker: str = "Ben") -> Quote:
    return Quote(
        text=text,
        turn_id=turn,
        speaker=speaker,
        offset_start_ms=offset_ms,
        offset_end_ms=offset_ms + 6_000,
        said_at=SAID,
        permalink="",
        recording_file=1,
    )


def flags(
    outcome: str = "",
    *,
    quotes: Sequence[Quote] = (),
    speakers: Sequence[str] = (),
    entities: Sequence[str] = (),
    terms: Sequence[str] = (),
    **fields: str,
) -> list[CheckFlag]:
    return check_flags(
        {"outcome": outcome, **fields},
        quotes,
        speakers=speakers,
        entities=entities,
        terms=terms,
    )


def marked(found: list[CheckFlag], category: str | None = None) -> list[str]:
    return [f.text for f in found if category is None or f.category == category]


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("Raise the limit to 18 for now", "18"),
        ("Budget is 1,200 per seat", "1,200"),
        ("Keep 2.5 as the ratio", "2.5"),
        ("Roll out at 18% first", "18%"),
        ("Spend $18 on it", "$18"),
        ("Spend € 1.5bn on it", "€ 1.5bn"),
        ("Charge 18 USD a seat", "18 USD"),
        ("Store 18 MB per user", "18 MB"),
        ("Cap latency at 200ms there", "200ms"),
        ("Wait 3 days before", "3 days"),
        ("Aim for 10–15% growth", "10–15%"),
        ("Aim for 10 to 15 seats", "10 to 15"),
        ("Ship on 2026-11-03 then", "2026-11-03"),
        ("Ship on 3 May then", "3 May"),
        ("Ship on Nov 3, 2026 then", "Nov 3, 2026"),
        ("Meet at 14:30 daily", "14:30"),
        ("Meet at 3pm daily", "3pm"),
        ("Hire twenty five people", "twenty five"),
        ("Hire one hundred people", "one hundred"),
        ("Cut half the queue", "half"),
    ],
)
def test_each_number_form_is_one_flag(text: str, number: str) -> None:
    assert marked(flags(text), "number") == [number]


@pytest.mark.parametrize("text", ["Keep the new one", "Plan Q3 work", "Make it 3x faster"])
def test_a_pronoun_one_or_a_number_inside_a_word_is_no_number(text: str) -> None:
    assert marked(flags(text), "number") == []


def test_a_speakers_name_is_marked_in_any_case_and_its_words_alone() -> None:
    found = flags("ask ana ruiz, then Ruiz signs off", speakers=["Ana Ruiz"])
    assert marked(found, "name") == ["ana ruiz", "Ruiz"]


def test_a_speaker_name_that_is_a_common_word_is_a_name_only_capitalised() -> None:
    assert marked(flags("We will ship it with Will", speakers=["Will"]), "name") == ["Will"]


def test_a_generic_speaker_label_names_nobody() -> None:
    assert marked(flags("The speaker agreed", speakers=["Speaker 1"]), "name") == []


def test_a_generic_speaker_label_flags_neither_a_name_nor_its_number() -> None:
    found = flags(
        "Speaker 2 owns the rollout at 18% with Speaker A, then Unknown Speaker and SPEAKER_00 review it",
        speakers=["Speaker 2", "Speaker A", "Unknown speaker", "SPEAKER_00"],
    )
    assert marked(found) == ["18%"]


def test_a_capitalised_run_the_entity_graph_types_is_a_name() -> None:
    found = flags("Roll out in Russia first", entities=["russia"])
    assert marked(found, "name") == ["Russia"]
    # Word by word when the run as a whole is no entity.
    found = flags("Roll out in Russia Kazakhstan next", entities=["kazakhstan"])
    assert marked(found, "name") == ["Russia Kazakhstan"]


def test_a_mid_sentence_run_of_capitalised_words_is_a_name_and_a_first_word_is_not() -> None:
    assert marked(flags("We hand it to Acme Billing today"), "name") == ["Acme Billing"]
    assert marked(flags("Billing moves first"), "name") == []
    # At a sentence's start a run counts from its second word.
    assert marked(flags("Then Acme Billing owns it. Payments Team helps"), "name") == [
        "Acme Billing"
    ]


def test_a_glossary_term_and_an_alias_are_terms_a_phrase_as_one() -> None:
    found = flags("Move the hot path to the edge cache and HPA", terms=["edge cache", "HPA"])
    assert marked(found, "term") == ["edge cache", "HPA"]


@pytest.mark.parametrize(
    ("word", "suggestion"),
    [("Russia", "Rusk"), ("rust", "Rusk"), ("run", ""), ("Russian", ""), ("rusk", "")],
)
def test_a_word_close_to_a_term_suggests_it(word: str, suggestion: str) -> None:
    found = flags(f"Pay with {word} credits", terms=["Rusk"])
    near = [(f.text, f.suggestion) for f in found if f.category == "term_near"]
    assert near == ([(word, suggestion)] if suggestion else [])


def test_a_long_term_is_close_at_three_edits_at_most() -> None:
    # Past three edits the distance is not counted: a 21-letter term would allow five.
    term = ["LoomSlackFollowBehind"]
    assert marked(flags("Ship the link to legal later", terms=term), "term_near") == []
    found = flags("Use LoomSlackFolowBehind there", terms=term)
    assert [(f.text, f.suggestion) for f in found if f.category == "term_near"] == [
        ("LoomSlackFolowBehind", "LoomSlackFollowBehind")
    ]


@pytest.mark.parametrize("word", ["caching", "cached", "caches", "cache's"])
def test_an_inflection_of_a_term_is_no_near_term(word: str) -> None:
    assert marked(flags(f"Turn on {word} now", terms=["cache"]), "term_near") == []


def test_a_term_inflected_the_other_way_is_no_near_term() -> None:
    assert marked(flags("Turn on the cache now", terms=["caching"]), "term_near") == []
    assert inflected("caching", "cache")
    assert not inflected("cachet", "cache")


def test_the_cap_keeps_numbers_first_then_near_terms() -> None:
    terms = [f"Zork{c}" for c in "abcdefghijkl"]  # 12 single-word terms
    near = " ".join(f"zork{c}x" for c in "abcdefghijkl")  # each one edit away
    found = flags(f"Pay 18 then 25 for {near}", terms=terms)
    assert len(found) == FLAGS_MAX
    assert [f.category for f in found[:2]] == ["number", "number"]
    assert marked(found, "number") == ["18", "25"]
    assert len(marked(found, "term_near")) == FLAGS_MAX - 2
    assert marked(found, "term_near") == [f"zork{c}x" for c in "abcdefgh"]


def test_a_text_flagged_twice_keeps_its_first_place() -> None:
    found = flags(
        "Roll out at 18%",
        reasoning="Because 18% holds",
        quotes=[quote("Ben: at 18% then")],
    )
    assert [(f.text, f.field) for f in found if f.category == "number"] == [("18%", "outcome")]
    # Whitespace and case aside, one flag per text and category.
    found = flags("Hand it to Acme  Billing", reasoning="So acme billing owns it")
    assert [(f.text, f.field) for f in found] == [("Acme  Billing", "outcome")]


def test_a_quotes_speaker_label_is_not_flagged_and_offsets_count_from_the_quote() -> None:
    q = quote("Ana Ruiz: we ship in Russia at 18%", speaker="Ana Ruiz")
    found = flags(quotes=[q], speakers=["Ana Ruiz"], entities=["russia"])
    assert [(f.category, f.text) for f in found] == [("number", "18%"), ("name", "Russia")]
    for f in found:
        assert q.text[f.char_start : f.char_end] == f.text
        assert (f.field, f.quote_index) == ("quote", 0)


def test_a_flag_takes_its_own_quotes_turn_and_a_field_takes_the_outcome_quotes() -> None:
    first = quote("Ben: we pick Rusk", turn=4, offset_ms=754_000)
    later = quote("Ana: at 18%", turn=9, offset_ms=5_000, speaker="Ana")
    found = flags(
        "Ship in Russia", quotes=[first, later], speakers=["Ben", "Ana"], entities=["russia"]
    )
    by_text = {f.text: f for f in found}
    assert (by_text["18%"].quote_index, by_text["18%"].offset_ms) == (1, 5_000)
    assert (by_text["Russia"].field, by_text["Russia"].offset_ms) == ("outcome", 754_000)
    assert by_text["Russia"].said_at == SAID


def test_no_quote_leaves_a_flag_untimed() -> None:
    (found,) = flags("Pay 18")
    assert (found.offset_ms, found.said_at, found.quote_index) == (None, None, None)


def test_the_ac_t8_decision_flags_its_number_name_and_near_term() -> None:
    q = quote("Ben: Let's roll out payments in Russia at 18%")
    found = flags(
        "Roll out payments in Russia at 18%",
        quotes=[q],
        speakers=["Ben"],
        entities=["russia"],
        terms=["Rusk"],
    )
    assert [(f.category, f.text, f.suggestion) for f in found] == [
        ("number", "18%", ""),
        ("name", "Russia", ""),
        ("term_near", "Russia", "Rusk"),
    ]
    assert all(f.field == "outcome" for f in found)


def test_entity_candidates_are_each_capitalised_run_whole_and_word_by_word() -> None:
    got = entity_candidates(
        {"outcome": "Hand it to Acme Billing", "reasoning": "Russia first"},
        [quote("Ben: in Russia")],
    )
    assert set(got) >= {"acme billing", "acme", "billing", "russia", "ben"}
    assert len(got) == len(set(got))
