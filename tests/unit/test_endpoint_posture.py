"""A model call for a restricted scope goes to a plain-HTTP or keyless endpoint only when
its host is loopback or allowed with a reason (`server.llm.endpoint_posture`): the
posture of a URL, the loopback rule, the scope rule with a directory that restricts,
does not, or cannot be read, the namespaces a call's text was read from, the hosts seen
called insecurely, and when a job's batch keeps each namespace apart."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.auth import directory as directory_mod
from server.core import ttl_cache
from server.core.errors import ModelEndpointInsecure
from server.core.hosts import is_loopback_host
from server.llm import endpoint_posture as ep
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.posture_world import MIRROR, ORG, RestrictedDirectory

INSECURE = "http://emb.internal:8080/v1/embeddings"


@pytest.fixture
def names() -> Iterator[RestrictedDirectory]:
    """The process's directory, put back after the test."""
    kept = directory_mod._directory
    d = RestrictedDirectory(frozenset({"secret"}))
    directory_mod.use_directory(d)  # type: ignore[arg-type]
    yield d
    directory_mod.use_directory(kept)


async def _held(
    url: str = INSECURE, *, keyed: bool = False, org: str = ORG, namespace: str
) -> bool:
    """Whether the call is refused before it is sent (`check` raises)."""
    try:
        await ep.check(url, keyed=keyed, org=org, namespace=namespace)
    except ModelEndpointInsecure:
        return True
    return False


@pytest.mark.parametrize(
    ("url", "keyed", "want"),
    [
        ("https://api.example/v1", True, "ok"),
        ("http://api.example/v1", True, "plain_http"),
        ("https://api.example/v1", False, "keyless"),
        ("http://api.example/v1", False, "plain_http"),
    ],
)
def test_plain_http_is_named_before_a_missing_key(url: str, keyed: bool, want: str) -> None:
    assert ep.posture(url, keyed=keyed) == want


@pytest.mark.parametrize("host", ["localhost", "127.0.0.2", "::1", "::ffff:127.0.0.1"])
def test_loopback_hosts(host: str) -> None:
    assert is_loopback_host(host)


# A name under localhost is not loopback: a resolver may send it upstream.
@pytest.mark.parametrize(
    "host",
    ["a.localhost", "localhost.", "localhost.example", "127.example", "0.0.0.0", "10.0.0.1", ""],
)
def test_hosts_that_only_look_local_are_not_loopback(host: str) -> None:
    assert not is_loopback_host(host)


async def test_a_restricted_namespace_is_held_from_an_insecure_endpoint(names) -> None:
    assert await _held(namespace="secret")
    assert await _held(keyed=True, namespace="secret")
    assert not await _held(namespace="open")


async def test_a_secure_endpoint_takes_a_restricted_call(names) -> None:
    url = "https://emb.internal/v1/embeddings"
    assert not await _held(url, keyed=True, namespace="secret")
    assert await _held(url, namespace="secret")


async def test_a_mirror_is_restricted_whatever_the_directory_says(names) -> None:
    assert await _held(namespace=MIRROR)


@pytest.mark.parametrize("namespace", ["", "-", "*"])
async def test_a_call_for_the_whole_org_is_restricted_whatever_the_directory_says(
    names, namespace: str
) -> None:
    # An org whose only restricted content is a mirror: the directory restricts nothing,
    # and a call for the whole org may carry the mirror's text.
    names.restricted = frozenset()
    assert await _held(namespace=namespace)
    assert not await _held(namespace="open")


async def test_a_directory_that_cannot_be_read_holds_the_call(names) -> None:
    names.broken = True
    assert await _held(namespace="open")


@pytest.mark.parametrize(("carried", "held"), [({"secret"}, True), ({MIRROR}, True), ({""}, False)])
async def test_a_call_is_judged_by_the_namespaces_its_text_was_read_from(
    names, carried: set[str], held: bool
) -> None:
    with ep.carrying(["open", *carried]):
        assert await _held(namespace="open") == held
    # Outside the block the call is judged by its own namespace again.
    assert not await _held(namespace="open")


async def test_text_of_another_org_is_judged_in_that_org(names) -> None:
    with ep.carrying([(ORG, "secret")]):
        assert await _held(org="beta", namespace="open")
    with ep.carrying(["secret"]):  # the call's own org, where `secret` is not restricted
        assert not await _held(org="beta", namespace="open")


async def test_the_refusal_says_how_the_endpoint_was_called(names) -> None:
    with pytest.raises(ModelEndpointInsecure, match="was called with no key"):
        await ep.check("https://classify.example/v1", keyed=False, org=ORG, namespace="secret")
    with pytest.raises(ModelEndpointInsecure, match="is plain HTTP"):
        await ep.check(INSECURE, keyed=True, org=ORG, namespace="secret")


async def test_the_refusal_names_the_local_root_the_assistant_answers_through(
    names, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The assistant sends every turn there while it is the assistant's provider, whatever
    the provider of model calls."""
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "assistant_provider", "local")
    monkeypatch.setattr(settings, "local_llm_base_url", "http://models.example:11434/v1")
    turn = "http://models.example:11434/v1/chat/completions"
    with pytest.raises(ModelEndpointInsecure, match="^The model endpoint in local_llm_base_url "):
        await ep.check(turn, keyed=False, org=ORG, namespace="secret")


@pytest.mark.parametrize("org", ["", "-", "*"])
async def test_a_call_naming_no_org_carries_no_tenant_content(names, org: str) -> None:
    names.broken = True
    assert not await _held(org=org, namespace="secret")


@pytest.mark.parametrize(
    ("allowed", "url"),
    [
        ('{"emb.internal": "lab model server"}', INSECURE),
        ('{"EMB.Internal.": "lab model server"}', INSECURE),
        ('{"emb.internal": "lab model server"}', "http://EMB.internal.:8080/v1/embeddings"),
    ],
)
async def test_an_allowed_host_takes_a_restricted_call(
    names, monkeypatch: pytest.MonkeyPatch, allowed: str, url: str
) -> None:
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", allowed)
    assert not await _held(url, namespace="secret")
    # Another host is still held.
    assert await _held("http://other.internal/v1/embeddings", namespace="secret")


@pytest.mark.parametrize(
    "url", ["http://localhost:11434/v1", "http://127.0.0.1:8080/v1", "http://[::1]/v1"]
)
async def test_a_loopback_endpoint_takes_a_restricted_call(names, url: str) -> None:
    assert not await _held(url, namespace="secret")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    return clock


def test_a_host_keeps_its_worst_posture_until_an_hour_passes_without_it(clock) -> None:
    """A gateway that serves keyed chat and takes keyless reranks stays listed: its keyed
    calls do not say the keyless ones stopped."""
    ep._observe("gw.example", "keyless")
    ep._observe("gw.example", "ok")
    assert ep.observed() == {"gw.example": "keyless"}
    clock.advance(ep._SEEN_FOR_S - 60)
    ep._observe("gw.example", "plain_http")
    ep._observe("gw.example", "keyless")
    assert ep.observed() == {"gw.example": "plain_http"}  # the worse of the two
    clock.advance(ep._SEEN_FOR_S - 1)
    assert ep.observed() == {"gw.example": "plain_http"}
    clock.advance(1)
    assert ep.observed() == {}


def test_a_batch_splits_by_namespace_only_while_an_endpoint_may_hold_a_call(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    assert not ep.keeps_namespaces_apart()  # the defaults: https or loopback endpoints only
    monkeypatch.setattr(settings, "embedding_base_url", "http://emb.internal:8080/v1")
    assert ep.keeps_namespaces_apart()
    monkeypatch.setattr(
        settings, "model_endpoint_insecure_allowed", '{"emb.internal": "lab model server"}'
    )
    assert not ep.keeps_namespaces_apart()
    monkeypatch.setattr(settings, "embedding_base_url", "http://localhost:8080/v1")
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", "{}")
    assert not ep.keeps_namespaces_apart()
    ep._observe("rerank.example", "keyless")  # an https endpoint that took a call with no key
    assert ep.keeps_namespaces_apart()
    ep._observe("rerank.example", "ok")  # a keyed call to it changes nothing
    assert ep.keeps_namespaces_apart()
    clock.advance(ep._SEEN_FOR_S)
    assert not ep.keeps_namespaces_apart()


def test_a_root_the_settings_do_not_name_splits_a_batch_as_a_setting_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider switch's rebuild target, which the settings name only once it serves."""
    assert ep.keeps_namespaces_apart("http://emb.internal:8080/v1")
    assert not ep.keeps_namespaces_apart("https://emb.internal/v1", "http://localhost:8080/v1", "")
    monkeypatch.setattr(
        settings, "model_endpoint_insecure_allowed", '{"emb.internal": "lab model server"}'
    )
    assert not ep.keeps_namespaces_apart("http://emb.internal:8080/v1")
    assert ep.observed() == {}  # naming a root is not a call to it


def test_the_token_exchange_is_not_a_content_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "inference_token_url", "http://idp.example/token")
    assert "inference_token_url" not in dict(settings.model_endpoints())
    assert not ep.keeps_namespaces_apart()


async def test_a_batch_keeps_namespaces_apart_even_when_they_render_one_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.llm import customer

    rows = [customer.Attribution(ORG, ns) for ns in ("secret", "open", "secret")]
    # A header that renders the same for every namespace of the org.
    monkeypatch.setattr(settings, "inference_identity_headers_json", '{"X-Org": "{org}"}')
    assert list((await customer.groups(rows)).values()) == [[0, 1, 2]]
    monkeypatch.setattr(settings, "embedding_base_url", "http://emb.internal:8080/v1")
    groups = await customer.groups(rows)
    assert [(who.namespace, at) for who, at in groups.items()] == [
        ("secret", [0, 2]),
        ("open", [1]),
    ]
