"""The grammar of a vocabulary code ref, `[<repo>:]<path>[#<symbol>]`: every repository
form `--repo` takes parses, a path never leaves the repository, the id form a ref is
stored in splits back into its parts, and a stored ref's key is the same in every build."""

from __future__ import annotations

import pytest

from server.identity.domain.code_refs import (
    ParsedRef,
    RefSyntax,
    parse_ref,
    ref_key,
    shown_ref,
    split_stored,
    stored_ref,
)


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("models/customer.py#Customer", ParsedRef("", "models/customer.py", "Customer")),
        ("models/customer.py", ParsedRef("", "models/customer.py", "")),
        (
            "acme/billing:models/customer.py#Customer.save",
            ParsedRef("acme/billing", "models/customer.py", "Customer.save"),
        ),
        ("repo:0123456789:src/x.py#X", ParsedRef("repo:0123456789", "src/x.py", "X")),
        ("0123456789:src/x.py", ParsedRef("0123456789", "src/x.py", "")),
        (
            "git@github.com:acme/billing.git:src/x.py#X",
            ParsedRef("git@github.com:acme/billing.git", "src/x.py", "X"),
        ),
        (
            "https://github.com/acme/billing:src/x.py#X",
            ParsedRef("https://github.com/acme/billing", "src/x.py", "X"),
        ),
        (
            "ssh://git@host:2222/acme/billing.git:x.py",
            ParsedRef("ssh://git@host:2222/acme/billing.git", "x.py", ""),
        ),
        ("code-billing:x.py", ParsedRef("code-billing", "x.py", "")),
        # A C++ symbol keeps its `::`; the path is normalised.
        ("acme/eng:src/./a//b.cc#ns::Thing", ParsedRef("acme/eng", "src/a/b.cc", "ns::Thing")),
        ("  acme/eng:a/../b.py  ", ParsedRef("acme/eng", "b.py", "")),
        # With no repository written, a path's `:` is the separator: `src/a` is also an
        # `owner/name`, and the resolver refuses it as a repository it does not know.
        ("src/a:b.py", ParsedRef("src/a", "b.py", "")),
    ],
)
def test_a_ref_parses_into_repository_path_and_symbol(text: str, parsed: ParsedRef) -> None:
    assert parse_ref(text) == parsed


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("a.py#X#Y", "hash_in_symbol"),
        ("acme/billing:src/a:b.py", "colon_in_path"),
        ("git@github.com:acme/billing.git:src/a:b.py", "colon_in_path"),
        ("https://github.com/acme/billing:src/a:b.py", "colon_in_path"),
        ("ssh://git@host:2222/acme/billing.git:src/a:b.py", "colon_in_path"),
        ("acme/billing:", "no_path"),
        ("acme/billing:.", "no_path"),
        ("#X", "no_path"),
        ("acme/billing:/etc/passwd", "path_escape"),
        ("acme/billing:../other/x.py", "path_escape"),
        ("acme/billing:a/../../x.py", "path_escape"),
        ("..", "path_escape"),
    ],
)
def test_a_ref_that_does_not_parse_names_why(text: str, reason: str) -> None:
    with pytest.raises(RefSyntax) as refused:
        parse_ref(text)
    assert refused.value.reason == reason


def test_the_stored_form_splits_back_and_is_itself_a_ref() -> None:
    stored = stored_ref("0123456789", "src/x.py", "ns::X")
    assert stored == "0123456789:src/x.py#ns::X"
    assert split_stored(stored) == ("0123456789", "src/x.py", "ns::X")
    assert parse_ref(stored) == ParsedRef("0123456789", "src/x.py", "ns::X")
    assert split_stored(stored_ref("0123456789", "x.py", "")) == ("0123456789", "x.py", "")
    assert shown_ref("acme/billing", "x.py", "") == "acme/billing:x.py"
    assert shown_ref("acme/billing", "x.py", "X") == "acme/billing:x.py#X"


def test_a_stored_refs_key_is_fixed_and_tells_two_refs_apart() -> None:
    symbol, file = "0123456789:models/customer.py#Customer", "0123456789:models/customer.py"
    # Pinned: a row keyed on it must be found again by the next build.
    assert ref_key(symbol) == "f34b44287a52964c"
    assert ref_key(symbol) == ref_key(symbol) and ref_key(file) != ref_key(symbol)
