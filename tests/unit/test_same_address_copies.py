"""The copies a mirror's other sources keep of the items a write stores
(`sources.same_address_copies`): each item address with every source's suffix, the
write's own URIs left out, sorted and without repeats."""

from __future__ import annotations

import pytest

from server.knowledge.domain.sources import mirror_uri, same_address_copies


@pytest.mark.parametrize(
    ("uris", "registrations", "copies"),
    [
        (["https://h/p#s2"], [], []),
        (["https://h/p#s2"], ["s1", "s2"], ["https://h/p#s1"]),
        # The writer alone: its own URI is the one copy, so nothing more is read.
        (["https://h/p#s2"], ["s2"], []),
        # A registration the replica has not yet seen writing still finds the others.
        (["https://h/p#s2"], ["s1"], ["https://h/p#s1"]),
        # The address is the text before the last `#`, an anchor kept.
        (["https://h/p#part#s2"], ["s1", "s2"], ["https://h/p#part#s1"]),
        (["https://h/p"], ["s1", "s2"], []),
        (["p#s1", "p#s2"], ["s3", "s1", "s2", "s3"], ["p#s3"]),
        (["b#s1", "a#s1"], ["s2", "s1"], ["a#s2", "b#s2"]),
    ],
    ids=[
        "no registrations",
        "another source",
        "the writer alone",
        "writer not yet seen",
        "anchored address",
        "no suffix",
        "given URIs left out",
        "sorted",
    ],
)
def test_the_copies_of_an_address(
    uris: list[str], registrations: list[str], copies: list[str]
) -> None:
    assert same_address_copies(uris, registrations) == copies


def test_every_address_takes_every_registration_given_once() -> None:
    # The registrations reach each address, even when they come as a generator.
    uris = [mirror_uri("doc://a", "s1"), mirror_uri("doc://b", "s1")]
    got = same_address_copies(uris, (s for s in ["s1", "s2"]))
    assert got == [mirror_uri("doc://a", "s2"), mirror_uri("doc://b", "s2")]
