import pytest
from loom_source_worker._syntax import https_origin, loopback_http_origin, visible_ascii


def test_visible_ascii_bounds_length_and_characters() -> None:
    assert visible_ascii("a" * 8, 8)
    assert not visible_ascii("", 8)
    assert not visible_ascii("a" * 9, 8)
    assert not visible_ascii("a b", 8)
    assert not visible_ascii("a\x7f", 8)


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
