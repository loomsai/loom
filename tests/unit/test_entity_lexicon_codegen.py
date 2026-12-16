"""The noun lexicon generator reads WordNet's noun database into the two sections the
canonical entity form uses. CI has no WordNet archive, so these tests feed it a few
synset lines in the database's own format."""

from __future__ import annotations

from scripts.codegen.entity_lexicon import lexicon_text, license_comment, noun_lemmas

_DATA_NOUN = "\n".join(
    [
        "  1 This software and database is being provided to you, the LICENSEE, by  ",
        "00000001 03 n 02 kit 0 outfit 0 000 | gear",
        "00000002 15 n 01 Mars 0 000 | a planet",
        "00000003 15 n 02 United_States 0 U.S. 0 000 | a country",
        "00000004 15 n 01 Paris 0 000 | a city",
        "00000005 04 n 01 service 0 000 | work done",
        "00000006 04 n 02 web_site 0 ox 0 000 | two words, and a word too short",
        "00000007 04 n 01 Kerala 0 000 | a name that does not end in s",
        "00000008 18 n 01 Sessions 0 000 | a surname that is also a plural",
        "00000009 04 n 03 session 0 mar 0 aid 0 000 | the singulars of three names",
        "0000000b 18 n 01 Mars 0 000 | the place is a god as well",
        "0000000c 26 n 01 AIDS 0 000 | an acronym that reads as a plural",
        "0000000a 04 n 0b a 0 b 0 c 0 d 0 e 0 f 0 g 0 h 0 i 0 j 0 eleven 0 000 | hex count",
    ]
)


def test_lemmas_are_read_as_written_with_a_hex_word_count() -> None:
    lemmas = noun_lemmas(_DATA_NOUN)
    assert [lemma for lemma, _ in lemmas[:6]] == [
        "kit",
        "outfit",
        "Mars",
        "United_States",
        "U.S.",
        "Paris",
    ]
    assert lemmas[2] == ("Mars", 15)
    assert lemmas[-1] == ("eleven", 4) and len(lemmas) == 16 + 11


def test_proper_nouns_ending_in_s_and_one_word_common_nouns_are_kept() -> None:
    text = lexicon_text(_DATA_NOUN, "WordNet Release 3.0\n\nline  \n")
    body = text[text.index("[proper]") :].splitlines()
    proper = body[1 : body.index("[common]")]
    common = body[body.index("[common]") + 1 :]
    # "Mars", a place among its senses, stays beside its singular "mar", and so does
    # "AIDS", written in capitals; "Sessions", a surname, does not.
    assert proper == ["aids", "mars", "paris", "u.s", "united states"]
    assert common == ["aid", "eleven", "kit", "mar", "outfit", "service", "session"]


def test_the_license_is_carried_as_comment_lines() -> None:
    assert license_comment("WordNet Release 3.0\n\nTitle to copyright  \n") == (
        "# WordNet Release 3.0\n#\n# Title to copyright\n"
    )
