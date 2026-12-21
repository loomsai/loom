"""`ServiceBackend`: the profiles a service holds decide which reader a claimed source
gets, and a profile's credential leaves only for the profile's own origin."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker.service_backend import (
    Profile,
    ServiceBackend,
    load_profiles,
    parse_profile,
)
from loom_source_worker.sync import SyncLimits, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import ReaderError
from site_fakes import BINDING
from turn_fakes import Loom, Pages

_PAGES = {"reader": "pages", "documents": {"a": "text a"}}


def _profile(document: dict[str, Any], **options: Any) -> Profile:
    return parse_profile(json.dumps(document).encode(), **options)


async def _turn(loom: Loom, backend: ServiceBackend) -> str:
    """One turn of the source the server answers; its outcome."""
    report = await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    return report.outcome


async def test_a_claimed_source_gets_the_reader_of_its_profile() -> None:
    """Fails when the claim does not list the worker's readers and digests, or the
    reader is built from anything but the profile the source was approved on."""
    profile, other = _profile(_PAGES), _profile({**_PAGES, "documents": {"b": "text b"}})
    backend = ServiceBackend([profile, other], {"pages": Pages})
    loom = Loom(digest=profile.digest)

    assert await _turn(loom, backend) == "done"

    assert loom.sent("claim") == [
        {"readers": ["pages"], "profile_digests": sorted([profile.digest, other.digest])}
    ]
    assert [put["document_id"] for put in loom.sent("put")] == ["a"]
    assert loom.sent("commit")[-1]["error"] == ""


async def test_a_digest_the_worker_does_not_hold_ends_the_turn_with_mapping_changed() -> None:
    """Fails when a source approved on a profile the worker does not hold, or on a held
    profile for another reader, is read, or its turn ends on another code."""
    profile = _profile(_PAGES)
    built: list[Pages] = []

    def pages(held: Profile) -> Pages:
        built.append(Pages(held))
        return built[-1]

    backend = ServiceBackend([profile], {"pages": pages, "feeds": pages})
    for answered in (Loom(digest="e" * 64), Loom(digest=profile.digest, reader="feeds")):
        assert await _turn(answered, backend) == "done"
        (last,) = answered.sent("commit")
        assert (last["done"], last["error"]) == (True, "mapping_changed")
        assert not answered.sent("put") and not answered.sent("stored")
    assert [reader.bound for reader in built] == [[]]


async def test_a_reader_the_worker_has_no_class_for_is_tool_not_allowed() -> None:
    """Fails when a profile whose reader this build does not run stops the process, is
    not claimed, or ends its turn on another code."""
    profile = _profile({"reader": "feeds", "url": "/feed"})
    backend = ServiceBackend([profile], {"pages": Pages})
    loom = Loom(digest=profile.digest, reader="feeds")

    assert await _turn(loom, backend) == "done"

    assert loom.sent("claim")[0]["readers"] == ["feeds"]
    assert loom.sent("commit")[-1]["error"] == "tool_not_allowed"


def test_a_profile_its_reader_does_not_admit_stops_the_backend() -> None:
    """Fails when a profile that fails its reader's validation is held anyway."""
    with pytest.raises(ValueError, match="names its documents"):
        ServiceBackend([_profile({"reader": "pages"})], {"pages": Pages})


@pytest.mark.parametrize(
    "document",
    [
        ["pages"],
        {"documents": {}},
        {"reader": "Pages"},
        {"reader": "pages", "origin": "http://docs.example"},
        {"reader": "pages", "origin": "https://docs.example/wiki"},
        {"reader": "pages", "credential_file": "/run/credentials/docs"},
        {"reader": "pages", "origin": "https://docs.example", "credential_file": "docs"},
    ],
)
def test_a_file_that_is_no_profile_is_refused(document: Any) -> None:
    """Fails when a profile without a reader's name, with an origin that is not an
    https origin, or with a credential file and no origin to send it to is accepted."""
    with pytest.raises(ValueError):
        parse_profile(json.dumps(document).encode())
    with pytest.raises(ValueError):
        parse_profile(b'{"reader": "pages", "reader": "feeds"}')


def test_a_directory_holds_at_most_what_a_claim_names(tmp_path: Path) -> None:
    """Fails when a worker starts with more profiles than one claim can list, so some
    source it holds a profile for is never offered."""
    for number in range(64):
        (tmp_path / f"p{number:02}.json").write_text(json.dumps({**_PAGES, "n": number}))
    (tmp_path / "notes.txt").write_text("not a profile")
    assert len(load_profiles(tmp_path)) == 64
    (tmp_path / "p64.json").write_text(json.dumps({**_PAGES, "n": 64}))
    with pytest.raises(ValueError, match="than a claim names"):
        load_profiles(tmp_path)


def _secret(path: Path, text: str) -> None:
    fresh = path.with_suffix(".next")
    fresh.write_text(text)
    fresh.chmod(0o400)
    fresh.replace(path)


async def test_a_credential_file_is_sent_only_to_its_profiles_origin(tmp_path: Path) -> None:
    """Fails when the credential is not read again for each request, when a redirect
    or a path that names another host takes a request off the profile's origin, when a
    path the HTTP client refuses fails as anything but the reader's `protocol`, or when
    a profile without a credential file sends one."""
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/page"})

    transport = httpx.MockTransport(upstream)
    credential = tmp_path / "docs-token"
    _secret(credential, "first-credential")
    held = _profile(
        {"reader": "pages", "origin": "https://docs.example", "credential_file": str(credential)},
        transport=transport,
    ).upstream
    bare = _profile(
        {"reader": "pages", "origin": "https://open.example"}, transport=transport
    ).upstream
    assert held is not None and bare is not None
    deadline = asyncio.get_running_loop().time() + 30

    # The redirect is answered as it came, and followed by nobody.
    assert (await held.get("/page?x=1", deadline=deadline)).status_code == 302
    _secret(credential, "second-credential")
    await held.get("/page", deadline=deadline)
    await bare.get("/page", deadline=deadline)
    refused = (
        "//elsewhere.example/page",
        "https://elsewhere.example/page",
        "page",
        "/\\x",
        # What the HTTP client refuses to build a request for: a control character, a
        # path over its bound on a URL, and a lone surrogate, which has no UTF-8 form.
        "/pages/a\nb",
        "/" + "p" * 70_000,
        "/pages/\ud800",
    )
    for path in refused:
        with pytest.raises(ReaderError, match="^protocol$"):
            await held.get(path, deadline=deadline)
    credential.unlink()
    with pytest.raises(ReaderError, match="^reconnect_required$"):
        await held.get("/page", deadline=deadline)
    with pytest.raises(ReaderError, match="^timeout$"):
        await bare.get("/page", deadline=deadline - 60)

    assert [(str(sent.url), sent.headers.get("Authorization")) for sent in requests] == [
        ("https://docs.example/page?x=1", "Bearer first-credential"),
        ("https://docs.example/page", "Bearer second-credential"),
        ("https://open.example/page", None),
    ]
    await held.aclose()
    await bare.aclose()


async def test_an_upstream_that_answers_slowly_ends_at_the_deadline() -> None:
    """Fails when a GET goes on past its deadline while the upstream still sends its
    body, or ends as anything but the reader's `timeout`."""

    async def drip() -> AsyncIterator[bytes]:
        while True:
            yield b"a"
            await asyncio.sleep(0.005)

    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=drip())

    slow = _profile(
        {"reader": "pages", "origin": "https://docs.example"},
        transport=httpx.MockTransport(upstream),
    ).upstream
    assert slow is not None
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(ReaderError, match="^timeout$"):
        await asyncio.wait_for(slow.get("/page", deadline=started + 0.05), 2)

    assert loop.time() - started < 1
    await slow.aclose()


_CLAIMS = {"words": ["listing"], "fixtures": "/srv/fixtures", "fixtures_sha256": "0" * 64}


def test_a_conformance_block_is_part_of_the_digest_and_not_of_the_config() -> None:
    """Fails when a profile's `conformance` block reaches its reader's configuration,
    leaves its digest unchanged, or is admitted malformed."""
    plain, claiming = _profile(_PAGES), _profile({**_PAGES, "conformance": _CLAIMS})
    assert claiming.config == plain.config and "conformance" not in claiming.config
    assert claiming.digest != plain.digest
    assert claiming.conformance is not None and claiming.conformance.words == ("listing",)
    moved = _profile({**_PAGES, "conformance": {**_CLAIMS, "fixtures_sha256": "1" * 64}})
    assert moved.digest != claiming.digest
    for block in (
        {**_CLAIMS, "words": ["listing", "listing"]},
        {**_CLAIMS, "words": ["reading"]},
        {**_CLAIMS, "fixtures": "fixtures"},
        {"words": ["listing"], "fixtures": "/srv/fixtures"},
        {**_CLAIMS, "extra": True},
        ["listing"],
    ):
        with pytest.raises(ValueError, match="conformance block is malformed"):
            _profile({**_PAGES, "conformance": block})


async def test_a_qualification_plan_needs_a_block_and_a_reader(tmp_path: Path) -> None:
    """Fails when a profile without a block, or one whose reader this service does not
    run, gets a plan, or when a plan names another digest or credential mode."""
    token = tmp_path / "token"
    token.write_text("a-token")
    claiming = _profile({**_PAGES, "conformance": _CLAIMS})
    served = _profile(
        {
            **_PAGES,
            "origin": "https://wiki.example.com",
            "credential_file": str(token),
            "conformance": _CLAIMS,
        }
    )
    unrun = _profile({"reader": "feeds", "conformance": _CLAIMS})
    plain = _profile(_PAGES)
    backend = ServiceBackend([claiming, served, unrun, plain], readers={"pages": Pages})

    def binding(profile: Profile) -> SyncBinding:
        return dataclasses.replace(BINDING, reader=profile.reader, profile_digest=profile.digest)

    try:
        assert backend.qualification_plan(binding(plain)) is None
        assert backend.qualification_plan(binding(unrun)) is None
        plan = backend.qualification_plan(binding(claiming))
        assert plan is not None
        assert (plan.spec_digest, plan.credential_mode) == (claiming.digest, "none")
        plan = backend.qualification_plan(binding(served))
        assert plan is not None
        assert (plan.spec_digest, plan.credential_mode) == (served.digest, "service")
    finally:
        await backend.aclose()
