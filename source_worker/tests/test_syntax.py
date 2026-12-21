import pytest
from loom_source_worker._syntax import (
    WrittenTwice,
    https_origin,
    loads_once,
    loopback_http_origin,
    utf8_size,
    visible_ascii,
)


def test_visible_ascii_bounds_length_and_characters() -> None:
    assert visible_ascii("a" * 8, 8)
    assert not visible_ascii("", 8)
    assert not visible_ascii("a" * 9, 8)
    assert not visible_ascii("a b", 8)
    assert not visible_ascii("a\x7f", 8)


def test_utf8_size_counts_bytes_and_refuses_half_of_a_surrogate_pair() -> None:
    assert (utf8_size(""), utf8_size("a\u00e9\U0001f600")) == (0, 7)
    assert utf8_size("half \ud800 of a pair") is None
    assert utf8_size("\udfff") is None


@pytest.mark.parametrize(
    "origin", ["https://docs.example", "https://vault.example:8200", "https://[2600::1]:8443"]
)
def test_https_origin_accepts_exact_spelling(origin: str) -> None:
    assert https_origin(origin)


@pytest.mark.parametrize(
    "origin",
    [
        "http://docs.example",
        "https://Docs.example",
        "https://docs.example:443",
        "https://docs.example/",
        "https://docs.example/path",
        "https://docs.example?query",
        "https://user@docs.example",
    ],
)
def test_https_origin_refuses_other_spellings(origin: str) -> None:
    assert not https_origin(origin)


@pytest.mark.parametrize(
    "origin", ["http://127.0.0.1:8123", "http://127.8.9.1", "http://[::1]:8123"]
)
def test_a_plain_text_origin_is_a_loopback_literal(origin: str) -> None:
    assert loopback_http_origin(origin) and not https_origin(origin)


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8123",
        "http://10.0.0.5:8123",
        "http://clickhouse.example:8123",
        "http://127.0.0.1:8123/",
        "http://127.0.0.1:8123/play",
        "http://user@127.0.0.1:8123",
        "https://127.0.0.1:8443",
        "http://[::ffff:10.0.0.5]:8123",
    ],
)
def test_a_plain_text_origin_elsewhere_is_refused(origin: str) -> None:
    """Fails when plain text is admitted for a name, which may resolve anywhere, or for
    an address that is not this machine's."""
    assert not loopback_http_origin(origin)


@pytest.mark.parametrize(
    ("raw", "where"),
    [
        ('{"a": 1, "a": 1}', "a"),
        ('{"a": [{"b": 1}, {"c": 1, "c": "cnry-7d1e"}]}', "a[1].c"),
        ('{"a": {"b c": 1, "b c": 2}}', "a['b c']"),
        ('[{"b c": 1, "b c": 2}]', "[0]['b c']"),
        ('{"fields": {"redact": {"a.cnry-7d1e": 1, "a.cnry-7d1e": 2}}}', "fields.redact"),
        ('{"fields": {"keep": [{"cnry-7d1e": 1, "cnry-7d1e": 2}]}}', "fields.keep"),
        ('{"fields": {"cnry-7d1e": 1, "cnry-7d1e": 2}}', "fields"),
        ('{"a": {"fields": {"b": 1, "b": 2}}}', "a.fields.b"),
    ],
)
def test_a_key_written_twice_is_named_by_its_key_path(raw: str, where: str) -> None:
    """Fails when a key written twice at any depth, even with one value, is read, or
    is named otherwise than by its key path, or with a value. Under the field profile at
    the root, `fields`, the key path stops at the object that holds the key, since a key
    there is a path of the upstream record."""
    with pytest.raises(WrittenTwice) as refused:
        loads_once(raw)
    assert (refused.value.where, str(refused.value)) == (where, f"a key written twice at {where}")
    assert loads_once('{"a": [{"b": 1}, {"b": 2}]}') == {"a": [{"b": 1}, {"b": 2}]}


def test_a_document_written_once_is_not_walked() -> None:
    """Fails when a document that writes each key once is walked for a key written
    twice: one nested deeper than the walk reads is read as parsed."""
    deep = "[" * 2_000 + "]" * 2_000
    assert list(loads_once(f'{{"a": {deep}}}')) == ["a"]
