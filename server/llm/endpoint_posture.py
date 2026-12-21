"""Whether a model call may carry restricted content to its endpoint.

A plain-HTTP endpoint lets anyone on the path read what is sent, and a keyless one
answers whoever reaches it. A call for a restricted scope goes to such an endpoint only
when its host is loopback (`server.core.hosts.is_loopback_host`, never resolved) or
`model_endpoint_insecure_allowed` lists it with a reason; otherwise the model client
refuses it before a byte leaves (`check_request`, run by
`server.clients._http._on_request` on every request and every redirect hop). A sender off
the model client asks the same through `check`.

The scope is the call's attribution (`customer.attribution`), and the namespaces of the
text it carries that was read elsewhere (`carrying`: a rerank's candidates, the sentence
windows a knowledge search embeds to narrow its hits to a span, the rows and hits an
answer, a synthesis or a judge hands its model, the tool results an assistant answer's
turns carry). It is restricted when one of them is a mirror, a namespace the
directory may restrict (True when the directory cannot say), or no single namespace
(`UNNAMED`): a call for the whole org may carry any of its namespaces' text, a mirror's
included. A job's batch therefore keeps each namespace's rows apart while some endpoint
may hold a call (`keeps_namespaces_apart`), so one restricted namespace holds only its
own rows. A search embeds its query under the request's own namespace: the caller's
text, not content of the namespaces it reads. A call naming no org (the deployment's
own: the startup probe, the recalibration pairs) carries no tenant content; one made
under `customer.system` inside a request for an org (a corpus calibration) is judged by
that org, as `customer.require` judges the switch.

A refused call raises `ModelEndpointInsecure`, a `ModelCallRefused`: a request answers
503 MODEL_ENDPOINT_INSECURE, a background job leaves the scope's work for `HOLD_S` with
no attempt spent, and a reranker or classifier keeps its input order or the caller's
type. Each host called over plain HTTP or with no key in the last hour is kept for the
`model_endpoint_insecure` Health problem and the batch rule (`observed`).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

import httpx

from server.clients._http import KEY_HEADERS
from server.core import naming
from server.core.diagnostics import public_diagnostics
from server.core.errors import ModelEndpointInsecure
from server.core.hosts import is_loopback_host
from server.core.ttl_cache import TtlCache
from server.llm import customer
from server.llm.identity import NAMES_NONE
from server.settings import settings
from server.settings.catalog import parse_insecure_allowed, url_host

log = logging.getLogger(__name__)

Posture = Literal["ok", "plain_http", "keyless"]
# not a setting: how long a job leaves a scope's calls; a setting change ends no hold sooner
HOLD_S = 300.0
# How long a host stays listed after its last plain-HTTP or keyless call, so Health
# clears once a key is set. A keyless https host is unlisted after this long with no such
# call and on a restart; until its next call lists it again, a job's batch groups a whole
# org's rows and is held whole for `HOLD_S` (`keeps_namespaces_apart`).
# not a setting: it paces what Health lists and how a job's batch splits
_SEEN_FOR_S = 3600.0
# not a setting: how often one host and scope's refusal is logged again
_LOG_EVERY_S = 60.0

# The host, scope and restricted scope of each refusal logged in the last `_LOG_EVERY_S`;
# a key the bound drops is only logged again.
_logged: TtlCache[tuple[str, str, str, tuple[str, str]], bool] = TtlCache(
    _LOG_EVERY_S, name="llm.posture_logged", maxsize=1024
)
# Each (host, posture) this process called over plain HTTP or with no key, kept
# `_SEEN_FOR_S` after its last such call; the bound caps the hosts Health lists.
_seen: TtlCache[tuple[str, Posture], bool] = TtlCache(
    _SEEN_FOR_S, name="llm.posture_seen", maxsize=64
)
# The (org, namespace) pairs the text of the calls made inside `carrying` was read from;
# an org of "" is the call's own.
_carried: ContextVar[frozenset[tuple[str, str]]] = ContextVar(
    "loom_posture_carried", default=frozenset()
)


# The kinds of another namespace's records a request's answer may hold that its watcher
# checks the answer for (`note_quoted`): a tracker's records, a code namespace's items and
# pull requests.
RecordKind = Literal["tracker", "code"]


@dataclass
class Quotes:
    """What the answers of the requests made inside `watch_quotes` may hold beyond the
    namespace each is addressed to: the (org, namespace) pairs of the text (`scopes`), and
    the kinds of record whose namespace a request named as it put them in its answer
    (`records`, from `note_quoted`)."""

    scopes: set[tuple[str, str]] = field(default_factory=set)
    records: set[RecordKind] = field(default_factory=set)


_quoted: ContextVar[Quotes | None] = ContextVar("loom_posture_quoted", default=None)

# An Authorization header that names its scheme and no credential carries no key.
_BARE_SCHEMES = frozenset({"basic", "bearer"})

# What `carrying` takes for text whose namespace the caller cannot name: judged as text of
# no single namespace, so restricted.
UNNAMED = "*"


def posture(url: str | httpx.URL, *, keyed: bool) -> Posture:
    """How a call to `url` is sent. plain_http before keyless: an unencrypted send is the
    worse of the two."""
    scheme = url.scheme if isinstance(url, httpx.URL) else httpx.URL(url.strip()).scheme
    if scheme != "https":
        return "plain_http"
    return "ok" if keyed else "keyless"


def carries_key(headers: httpx.Headers) -> bool:
    """Whether a request carries a credential: an Authorization header with more than its
    scheme, or a provider's key header (`KEY_HEADERS`). A credential in the URL's query
    string is not one."""
    auth = headers.get("authorization", "").strip()
    if auth and auth.lower() not in _BARE_SCHEMES:
        return True
    return any(headers.get(name, "").strip() for name in KEY_HEADERS)


def allowed() -> Mapping[str, str]:
    """The hosts model_endpoint_insecure_allowed lists, host → reason, as set now."""
    return parse_insecure_allowed(settings.model_endpoint_insecure_allowed)


@contextlib.contextmanager
def carrying(scopes: Iterable[str | tuple[str, str]]) -> Iterator[None]:
    """Model calls made inside this block also carry text read from `scopes`, each a
    namespace of the call's own org or an (org, namespace) pair: a rerank's candidates or
    an answer's hits from a search across namespaces, a mirror or another org's bound
    index. Each call is judged by those as well as by the namespace it is for. A blank
    name is the call's own. The answer of a request watched (`watch_quotes`) may quote
    that text too, so the watch notes them."""
    pairs = (scope if isinstance(scope, tuple) else ("", scope) for scope in scopes)
    named = {(org, ns) for org, ns in pairs if ns}
    _note_quoted(named)
    token = _carried.set(_carried.get() | named)
    try:
        yield
    finally:
        _carried.reset(token)


@contextlib.contextmanager
def watch_quotes() -> Iterator[Quotes]:
    """What the answers of the requests made inside may hold of other namespaces' stored
    text: what their model calls carried (`carrying`) and the records they put in their
    answers (`note_quoted`). For a caller that hands those answers to a model later, as an
    assistant answer's turns do its tool results. A watch inside another keeps what is
    made inside it from the outer one: for a call whose answer the request reads for
    other parts only."""
    seen = Quotes()
    token = _quoted.set(seen)
    try:
        yield seen
    finally:
        _quoted.reset(token)


def note_quoted(org: str, namespace: str, *, records: RecordKind | None) -> None:
    """Note that this request's answer holds `records`, text `namespace` of `org` stores
    (a tracker's records beside a code search's history items), for the caller watching
    it (`watch_quotes`); nothing outside a watch. `None` for text of no kind the watcher
    checks an answer for (a code read's lessons). A blank namespace is `UNNAMED`."""
    _note_quoted([(org, namespace or UNNAMED)], records)


def _note_quoted(scopes: Iterable[tuple[str, str]], records: RecordKind | None = None) -> None:
    seen = _quoted.get()
    if seen is None:
        return
    own = customer.attribution().org  # a blank org is the call's own, as `_held` reads it
    seen.scopes.update((org or own, ns) for org, ns in scopes)
    if records is not None:
        seen.records.add(records)


async def _restricted_scope(scopes: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
    """The first of the (org, namespace) `scopes` a call carries text of that may hold
    restricted content (also where the directory cannot say), None for none."""
    scopes = list(dict.fromkeys(scopes))
    for org, ns in scopes:  # no directory read for these
        if ns in NAMES_NONE or naming.is_mirror_name(ns):
            return org, ns
    from server.auth import authz  # it imports the op modules

    for org, ns in scopes:
        if await authz.may_be_restricted(org, ns):
            return org, ns
    return None


async def _held(host: str, org: str, namespace: str) -> tuple[str, str] | None:
    """The restricted scope that holds a plain-HTTP or keyless call to `host` for (org,
    namespace), with the text `carrying` names; None when the call goes."""
    if is_loopback_host(host) or host in allowed():
        return None
    if org in NAMES_NONE:  # the deployment's own call carries no tenant content
        return None
    carried = sorted((o or org, ns) for o, ns in _carried.get())
    return await _restricted_scope([(org, namespace), *carried])


async def check(url: str, *, keyed: bool, org: str, namespace: str) -> None:
    """Raises ModelEndpointInsecure, logged, before a sender off the model client posts a
    call for (org, namespace), with the text `carrying` names, that may not go to `url`:
    a plain-HTTP or keyless one for a restricted scope, at a host neither loopback nor
    allowed."""
    seen = posture(url, keyed=keyed)
    if seen != "ok":
        await _refuse_if_held(url, url_host(url), seen, org, namespace)


async def check_request(request: httpx.Request) -> None:
    """`check` for a request of the model client, before anything is sent, with its
    attribution and its key headers (`carries_key`). A request marked
    `loom_posture=no_content` (the gateway's token exchange) carries none."""
    if request.extensions.get("loom_posture") == "no_content":
        return
    url = request.url
    seen = posture(url, keyed=carries_key(request.headers))
    host = url_host(url)
    _observe(host, seen)
    if seen != "ok":
        who = customer.attribution()
        await _refuse_if_held(str(url), host, seen, who.org, who.namespace)


async def _refuse_if_held(url: str, host: str, seen: Posture, org: str, namespace: str) -> None:
    if (restricted := await _held(host, org, namespace)) is not None:
        _log_held(host, (org, namespace), restricted)
        raise ModelEndpointInsecure(refusal_text(url, seen), hold_s=HOLD_S)


def keeps_namespaces_apart(*roots: str) -> bool:
    """Whether a job's batch keeps each namespace's rows apart (`identity.split_by`), so
    each call is judged by its own namespace: while some endpoint may hold a call (one of
    `insecure_hosts` that is not allowed), a call for the whole org would hold every
    namespace's rows. With none, an org's rows share calls. `roots` are API roots the job
    calls that the settings do not name: a provider switch's rebuild target."""
    exempt = allowed()
    endpoints = [*settings.model_endpoints(), *(("", root) for root in roots)]
    found = insecure_hosts(endpoints, observed())
    return any(host not in exempt for host in found)


def insecure_hosts(
    endpoints: Iterable[tuple[str, str]], seen: Mapping[str, str]
) -> dict[str, tuple[str, str]]:
    """Each host, not loopback, that an endpoint (setting, URL) names over plain HTTP, or
    that `seen` (`observed`) records as called plain HTTP or keyless: host → (posture,
    source), the source `settings` or `runtime`."""
    found: dict[str, tuple[str, str]] = {}
    for _, url in endpoints:
        if (host := url_host(url)) and posture(url, keyed=True) == "plain_http":
            found[host] = ("plain_http", "settings")
    for host, how in seen.items():
        if how != "ok":
            found.setdefault(host, (how, "runtime"))
    return {host: how for host, how in found.items() if not is_loopback_host(host)}


def refusal_text(url: str, seen: Posture) -> str:
    """The refusal: the endpoint by its setting (`settings.model_endpoints`), and its host
    only to a platform admin, as Health names it: a host is deployment detail."""
    label = label_of(url)
    what = f"The model endpoint in {label}" if label else "A model endpoint"
    host = f" ({url_host(url)})" if _platform_admin() else ""
    how = "is plain HTTP" if seen == "plain_http" else "was called with no key"
    return (
        f"{what}{host} {how} and this call is for a restricted scope, so nothing was sent. "
        "A platform admin allows its host with a reason in model_endpoint_insecure_allowed "
        "(Deployment settings, or `loom settings set`), or serves it over https with a key."
    )


def label_of(url: str) -> str:
    """The setting naming the endpoint a call to `url` goes to: of those at its scheme,
    host and port, the one whose path is the longest prefix of its path; '' for none."""
    target = httpx.URL(url)
    origin = (target.scheme, url_host(url), target.port)
    best, depth = "", -2
    for label, root in settings.model_endpoints():
        try:
            parsed = httpx.URL(root)
        except httpx.InvalidURL:
            continue
        if (parsed.scheme, url_host(root), parsed.port) != origin:
            continue
        path = parsed.path.rstrip("/")
        # A root whose path holds the call's beats one that only shares its host.
        score = len(path) if target.path == path or target.path.startswith(path + "/") else -1
        if score > depth:
            best, depth = label, score
    return best


def observed() -> dict[str, Posture]:
    """Each host this process called over plain HTTP or with no key in the last
    `_SEEN_FOR_S`, with the worse of the two (plain_http), for Health and the batch rule.
    A host that also takes keyed calls stays listed: a keyed call does not say the
    keyless ones stopped."""
    out: dict[str, Posture] = {}
    # Every live key: `_observe` keeps only plain-HTTP and keyless calls.
    for host, how in _seen.keys_where(lambda key: True):
        if out.get(host) != "plain_http":
            out[host] = how
    return out


def _observe(host: str, seen: Posture) -> None:
    """Notes a plain-HTTP or keyless call to `host`."""
    if seen != "ok":
        _seen.put((host, seen), True)


def _log_held(host: str, scope: tuple[str, str], restricted: tuple[str, str]) -> None:
    """One WARNING per host, scope and restricted scope a minute: the host, the call's org
    and namespace and, when another, the one whose text held it, never the URL's path or
    what the call carried. Nothing under private work or while a mirror-marked request's
    HTTP owner is bound (`public_diagnostics`), where log lines are dropped: a key kept for
    one would hold the org and the mirror's name, and silence the next public hold's line
    for a minute."""
    if not public_diagnostics():
        return
    key = (host, *scope, restricted)
    if key in _logged:
        return
    _logged.put(key, True)
    what = "/".join(name or UNNAMED for name in scope)
    if restricted != scope:
        what += " carrying text of " + "/".join(name or UNNAMED for name in restricted)
    log.warning(
        "model endpoint %s is plain HTTP or keyless: a call for %s that may carry restricted "
        "content was held (model_endpoint_insecure_allowed lists no such host)",
        host,
        what,
    )


def _platform_admin() -> bool:
    from server.auth import authz
    from server.auth.context import current_auth

    return authz.is_platform_admin(current_auth())
