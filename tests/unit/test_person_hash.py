"""One person's identifiers as a speaker erasure hashes them: the turn map's normalizer
and key format, salted by the org."""

from __future__ import annotations

import pytest

from server.erasure.domain import person_hash as ph
from server.knowledge.domain import discussion
from tests.unit import clickhouse_local


def test_an_email_hashes_as_its_lower_case_trimmed_form() -> None:
    assert ph.person_hash("acme", "email", "ANA@Acme.com ") == ph.person_hash(
        "acme", "email", "ana@acme.com"
    )


def test_a_name_hashes_with_its_spacing_and_case_folded() -> None:
    assert ph.person_hash("acme", "name", "Ana  Ruiz") == ph.person_hash("acme", "name", "ana ruiz")


def test_another_org_hashes_the_same_identifier_differently() -> None:
    assert ph.person_hash("acme", "email", "ana@acme.com") != ph.person_hash(
        "other", "email", "ana@acme.com"
    )


def test_a_blank_identifier_is_refused() -> None:
    with pytest.raises(ValueError):
        ph.person_hash("acme", "name", "")
    with pytest.raises(ValueError):
        ph.person_hash("acme", "email", "   ")


# Fails when the preview record, a request's narrowing and the stored scope hash one
# label two ways, so a confirmation's hash or selection no longer matches the preview's.
def test_labels_hash_sorted_and_distinct_as_one_name_each_and_a_blank_one_is_dropped() -> None:
    hashes = ph.label_hashes("acme", ["Ben Ode", "ana  ruiz", "Ana Ruiz", " ", ""])
    names = {ph.person_hash("acme", "name", n) for n in ("Ana Ruiz", "Ben Ode")}
    assert hashes == sorted(names)
    assert ph.label_hashes("acme", ["  "]) == []


def test_the_words_of_a_name_drop_its_punctuation() -> None:
    assert ph.name_tokens("Ana R.") == ("ana", "r")
    assert ph.local_part_tokens("ana.ruiz@acme.com") == ("ana", "ruiz")


def test_the_normalizer_is_the_turn_maps() -> None:
    assert ph.normalize_name is discussion.normalize_name


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("email", "Ana@Acme.com"),
        ("slack_id", "U0123ABC"),
        ("name", "Ana  Ruiz"),
        ("uid", "Slack:U0123ABC"),
        ("uid", "github:octo-Cat"),
    ],
)
def test_a_hashed_identifier_is_a_prefixed_speaker_key(kind: ph.Kind, value: str) -> None:
    """What lets SQL hash a stored speaker key: the kind's prefix and the normalized value
    are the org's key prefix and the speaker key."""
    assert ph.hash_prefix("acme", kind) + ph.normalize_identifier(kind, value) == (
        ph.key_prefix("acme") + discussion.speaker_key(kind, value)
    )


def test_a_slack_member_id_is_keyed_lower_case() -> None:
    assert discussion.speaker_key("slack_id", "U0123ABC") == "slack_id:u0123abc"


def test_an_upstream_id_keeps_its_case_under_a_lower_case_source_kind() -> None:
    assert ph.normalize_identifier("uid", " Slack : U0123ABC ") == "slack:U0123ABC"
    assert ph.person_hash("acme", "uid", "slack:U0123ABC") != ph.person_hash(
        "acme", "uid", "slack:u0123abc"
    )
    with pytest.raises(ValueError):
        ph.person_hash("acme", "uid", "slack:")


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        ("@Ana-María  Ruiz", "@Ana María Ruiz"),
        ("Ana@Acme.COM", "ana@acme.com"),
        ("<@U0123ABC>", "<@u0123abc>"),
        ("octo-Cat", "octo-Cat"),
        (" @ ", ""),
    ],
)
def test_a_form_is_hashed_as_a_text_writes_it(value: str, normalized: str) -> None:
    assert ph.normalize_form(value) == normalized
    assert ph.normalize_identifier("form", value) == normalized


def test_a_title_naming_the_person_is_found_as_written() -> None:
    needles = ph.title_token_sequences(["Ana Ruiz"], [])
    assert ph.text_names_person("Interview: Ana Ruiz", needles) == "Ana Ruiz"


def test_one_word_of_a_two_word_name_is_not_a_match() -> None:
    needles = ph.title_token_sequences(["Ana Ruiz"], [])
    assert ph.text_names_person("Ana joins the call", needles) is None
    assert ph.text_names_person("an interview", needles) is None


def test_a_short_name_is_never_looked_for() -> None:
    assert ph.title_token_sequences(["Al"], ["an@acme.com"]) == frozenset()


def test_a_run_is_found_whatever_its_case_and_spacing() -> None:
    needles = ph.title_token_sequences(["Ana Ruiz"], ["ana.ruiz@acme.com"])
    assert ph.text_names_person("Weekly sync with ANA  ruiz and Ben", needles) == "ANA  ruiz"
    assert ph.text_names_person("ana-ruiz-onboarding", needles) == "ana-ruiz"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("email", "Ana@Acme.com"),
        ("slack_id", "U0123ABC"),
        ("name", "Ana Ruiz"),
        ("name", "Ana R."),
        ("name", "ÅSA  Lind"),
    ],
)
def test_sql_hashes_a_stored_speaker_key_as_python_hashes_the_identifier(
    kind: ph.Kind, value: str
) -> None:
    rows = clickhouse_local.run(
        [],
        "SELECT lower(hex(SHA256(concat({prefix:String}, {key:String})))) AS h",
        {"prefix": ph.key_prefix("acme"), "key": discussion.speaker_key(kind, value)},
    )
    assert rows == [{"h": ph.person_hash("acme", kind, value)}]
