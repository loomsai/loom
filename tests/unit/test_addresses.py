"""`server.knowledge.domain.addresses` and the contact rule of `server.core.keyed_hash`:
the canonical form of each address shape, what it refuses, the 64-bit address key (the
same in Python and in ClickHouse SQL), and the item a mirrored copy is of."""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace

import pytest

from server.core.keyed_hash import contains_contact
from server.knowledge.domain import addresses
from server.knowledge.domain.addresses import (
    ADDRESS_CHARS_MAX,
    ENTITY_KEY_CHARS_MAX,
    EntityRef,
    canonical,
    entity_address,
    key,
    parse_entity,
    person_address,
    strip_mirror,
)
from tests.unit import clickhouse_local

SID = "0b6f3a52-9c1e-4d7a-8e21-5f4c3b2a1d09"
OTHER_SID = "7d1e9c40-2b5a-4f3e-9a61-0c8d7e6f5a43"


@pytest.mark.parametrize(
    ("given", "want"),
    [
        ("  kb://docs/a.md \n", "kb://docs/a.md"),
        # a mirrored copy names its item
        (f"kb://docs/a.md#{SID}", "kb://docs/a.md"),
        # only the lower-case id a mirror writes is a suffix
        (f"kb://docs/a.md#{SID.upper()}", f"kb://docs/a.md#{SID.upper()}"),
        # a cut leaves no blank and no second suffix behind: the result is its own form
        (f"kb://docs/a.md #{SID}", "kb://docs/a.md"),
        (f"kb://docs/a.md#{OTHER_SID}#{SID}", "kb://docs/a.md"),
        (f"kb://docs/a.md #{OTHER_SID} #{SID}", "kb://docs/a.md"),
        ("https://example.com/p #setup", "https://example.com/p"),
        ("kb://docs/a.md#intro", "kb://docs/a.md#intro"),
        ("s3://bucket/key?versionId=3", "s3://bucket/key?versionId=3"),
        (
            "HTTPS://Docs.Example.COM/Guide/Start?Tab=1#setup",
            "https://docs.example.com/Guide/Start?Tab=1",
        ),
        ("http://Ada:Secret@Example.com:8080/a", "http://Ada:Secret@example.com:8080/a"),
        # no parse and rebuild: an empty query and an encoded slash stay
        ("https://example.com/a%2Fb?", "https://example.com/a%2Fb?"),
        ("https://Example.com", "https://example.com"),
        (f"https://example.com/p#{SID}", "https://example.com/p"),
        ("ftp://Example.com/A#b", "ftp://Example.com/A#b"),
        ("entity:error/E42Abc", "entity:error/E42Abc"),
        ("ENTITY:Error/E42Abc", "entity:error/E42Abc"),
        ("entity:person/Ada Lovelace", "entity:person/ada lovelace"),
        ("entity:release/v1/rc", "entity:release/v1/rc"),
    ],
)
def test_canonical(given: str, want: str) -> None:
    assert canonical(given) == want
    assert canonical(want) == want
    assert key("acme", given) == key("acme", want)


@pytest.mark.parametrize(
    ("given", "code"),
    [
        ("", "address_invalid"),
        ("   ", "address_invalid"),
        ("kb://a\x00b", "address_invalid"),
        ("kb://a\tb", "address_invalid"),
        ("k" * (ADDRESS_CHARS_MAX + 1), "address_invalid"),
        (f"#{SID}", "address_invalid"),
        ("entity:error", "address_invalid"),
        ("entity:/x", "address_invalid"),
        ("entity:error//x", "address_invalid"),
        ("entity:9error/x", "address_invalid"),
        ("entity:error/" + "k" * (ENTITY_KEY_CHARS_MAX + 1), "address_invalid"),
        ("entity:person/ada@example.com", "contact_in_clear"),
        ("entity:account/<ada.l+x@mail.example.co.uk>", "contact_in_clear"),
    ],
)
def test_canonical_refuses(given: str, code: str) -> None:
    with pytest.raises(ValueError, match=f"^{code}$"):
        canonical(given)


def test_the_bounds_are_inclusive() -> None:
    longest = "k" * ADDRESS_CHARS_MAX
    assert canonical(longest) == longest
    assert entity_address("error", "k" * ENTITY_KEY_CHARS_MAX).endswith("k")


@pytest.mark.parametrize(
    "stored",
    [
        "kb://docs/guide.md",
        "notion://page/8f14e45f",
        "github://acme/app/issues/7",
        "s3://bucket/reports/q3.pdf?part=2",
        "file:///srv/docs/a b.md",
        "kb://docs/a.md#section-2",
        "https://docs.example.com/guide",
    ],
)
def test_a_stored_address_is_its_own_canonical_form(stored: str) -> None:
    assert canonical(stored) == stored
    assert canonical(f"{stored}#{SID}") == stored


def test_entity_addresses() -> None:
    assert entity_address("error", " E42 ") == "entity:error/E42"
    assert person_address("Human:Ada") == "entity:person/human:ada"
    assert person_address("STRASSE") == person_address("straße") == "entity:person/strasse"
    for kind in ("Error", "", "e" * 65, "a-b"):
        with pytest.raises(ValueError, match="^address_invalid$"):
            entity_address(kind, "x")
    with pytest.raises(ValueError, match="^contact_in_clear$"):
        person_address("ada@example.com")


def test_a_person_key_is_bounded_once_folded() -> None:
    """Folding lengthens `ß` to `ss`, so the bound applies to the folded key: a person
    address is its own canonical form, and its key never refuses."""
    half = "ß" * (ENTITY_KEY_CHARS_MAX // 2)
    folded = person_address(half)
    assert folded == canonical(folded) == f"entity:person/{'ss' * len(half)}"
    assert key("acme", folded)
    with pytest.raises(ValueError, match="^address_invalid$"):
        person_address(half + "ß")


def test_an_entity_key_ending_in_a_mirror_suffix_is_refused() -> None:
    """The canonical form would strip the suffix and name another entity."""
    with pytest.raises(ValueError, match="^address_invalid$"):
        person_address(f"ada#{SID}")
    assert canonical(f"entity:person/ada#{SID}") == person_address("ada")


def test_parse_entity() -> None:
    assert parse_entity("entity:error/a/b") == EntityRef("error", "a/b")
    assert parse_entity("Entity:Error/X") == EntityRef("error", "X")
    assert parse_entity("entity:error") is None
    assert parse_entity("kb://entity:error/x") is None


@pytest.mark.parametrize(
    "text",
    ["ada@example.com", "<ada@example.com>", "write to a.b+c@mail.example.co.uk today", "x@y.io"],
)
def test_a_contact_is_found(text: str) -> None:
    assert contains_contact(text)


@pytest.mark.parametrize(
    "text",
    [
        "ada",
        "human:user:ada",
        "ada@",
        "@home",
        "a@b",
        "ada@localhost",
        "@example.com",
        "ada at example dot com",
    ],
)
def test_no_contact_is_found(text: str) -> None:
    assert not contains_contact(text)


def test_the_key_is_the_first_eight_bytes_of_the_digest() -> None:
    digest = hashlib.sha256(b"acme\0kb://docs/a.md").digest()
    assert key("acme", "kb://docs/a.md") == int.from_bytes(digest[:8], "big")
    assert key("acme", f" kb://docs/a.md#{SID}") == key("acme", "kb://docs/a.md")
    assert key("acme", "HTTPS://Example.com/a#b") == key("acme", "https://example.com/a")
    # the org is in the digest; no namespace is
    assert key("acme", "kb://docs/a.md") != key("globex", "kb://docs/a.md")
    assert 0 < key("acme", "kb://docs/a.md") < 2**64


def test_a_zero_key_becomes_one(monkeypatch: pytest.MonkeyPatch) -> None:
    zero = SimpleNamespace(sha256=lambda _b: SimpleNamespace(digest=lambda: bytes(32)))
    monkeypatch.setattr(addresses, "hashlib", zero)
    assert key("acme", "kb://docs/a.md") == 1


def test_the_key_refuses_what_canonical_refuses() -> None:
    with pytest.raises(ValueError, match="^contact_in_clear$"):
        key("acme", "entity:person/ada@example.com")


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_sql_computes_the_same_key() -> None:
    """A statement that keys a canonical address in SQL gets the key Python writes."""
    found = clickhouse_local.run(
        [],
        "SELECT toString(reinterpretAsUInt64(reverse(substring("
        "SHA256(concat({org:String}, '\\0', {a:String})), 1, 8)))) AS k",
        {"org": "acme", "a": "entity:person/human:ada"},
    )
    assert int(found[0]["k"]) == key("acme", "entity:person/human:ada")


def test_strip_mirror() -> None:
    tag = f"source-id:{SID}"
    assert strip_mirror(f"kb://docs/a.md#{SID}", [tag, "team"]) == "kb://docs/a.md"
    # no ownership tag, another source's tag, or two tags: the address as stored
    assert strip_mirror(f"kb://docs/a.md#{SID}", []) == f"kb://docs/a.md#{SID}"
    other = f"source-id:{uuid.UUID(int=1)}"
    assert strip_mirror(f"kb://docs/a.md#{SID}", [other]) == f"kb://docs/a.md#{SID}"
    assert strip_mirror(f"kb://docs/a.md#{SID}", [tag, other]) == f"kb://docs/a.md#{SID}"
    assert strip_mirror("kb://docs/a.md", [tag]) == "kb://docs/a.md"
