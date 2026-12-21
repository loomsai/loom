"""HTTP transport with connection pooling, retries, and idempotency keys.

The transport identifies itself (`User-Agent`, `X-Loom-SDK`,
`X-Loom-Runtime`, `X-Loom-Retry-Count`), sends an `X-Request-Id` of the form
the server accepts and echoes (1 to 64 letters, digits, `.`, `_` or `-`),
never exposes the credential through `repr()`, names its server in a `repr()` or
an error without any `user:password@`, query or fragment
(`loom._address.server_shown`), parses `Retry-After` as seconds or an HTTP-date,
and hands back the response metadata (`CallResult`) when a caller asks for it.

It is built only on an http(s) address with a host that holds no `@`, and no `%40` in
its host part (`loom._address.sendable`). Before anything is sent it refuses a route
that is not a path on its server (`ValueError`) and a header of a call or of a stream
that a request cannot carry (`check_headers`): a name that is not an HTTP token, a name
the HTTP library keeps for itself (`_LIBRARY_HEADERS`), or a value that is not printable
ASCII text with no space at either end. The HTTP library is never handed such a header,
so the refusal is the same on every HTTP version.

It follows no redirect, and an answer with a redirect status is raised as an error,
never read as the op's answer (`_is_error`), whatever its `Location` holds
(`drop_location`).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import logging
import os
import platform
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from loom._address import not_sendable, path_shown, sendable, server_shown
from loom._logging import is_header_name, logger, redact_headers, redact_secret
from loom._not_applied import check_applied
from loom._protected_stream import protect_event_stream
from loom._version import __version__
from loom.credentials import (
    DEFAULT_SERVER,
    StoredLogin,
    _header_text,
    check_stored_address,
    config_source,
    config_value,
    default_profile,
    held_elsewhere,
    in_command_order,
    login_command,
    same_server,
    signed_in_server,
    stored_login,
)
from loom.errors import (
    _NEVER_RETRIED,
    DEFAULT_RETRY_AFTER_S,
    INVALID_RESPONSE_CODE,
    NETWORK_ERROR_CODE,
    AuthInvalid,
    BackendUnavailable,
    LoomError,
    PastTimeNotAnswered,
    RateLimited,
    _set_sdk_class,
    from_response,
)
from loom.machine import MachineLogin, machine_login
from loom.retry import DEFAULT_MAX_RETRY_AFTER_S, DEFAULT_RETRY_POLICY, RetryPolicy, coerce_policy
from loom.session_protection import (
    SessionProtection,
    SessionProtectionUnavailable,
    automatic_for,
    automatic_roots,
    decode_answer,
    has_protection,
    observation_scope,
    observe_response,
    refuse_response,
    require_automatic_allowed,
    response_roots,
)
from loom.token import TokenClaims, decode_token_claims

SDK_NAME = "loom-py"
#: Sent as `User-Agent` and `X-Loom-SDK` on every request.
SDK_IDENT = f"{SDK_NAME}/{__version__}"


def runtime_ident() -> str:
    """`python/3.12.3 linux x86_64`: the runtime the server sees in
    `X-Loom-Runtime`; free of anything identifying the host."""
    v = sys.version_info
    return f"python/{v.major}.{v.minor}.{v.micro} {sys.platform} {platform.machine() or 'unknown'}"


def parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Seconds to wait for a `Retry-After` header: a non-negative number
    (`"2"`, `"0.5"`) or an HTTP-date (RFC 7231 `Wed, 21 Oct 2026 07:28:00
    GMT`), measured from `now` (epoch seconds; default `time.time()`).
    Returns None when the header is absent or unparseable so the caller can
    pick its own delay; a date in the past is 0."""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:  # pragma: no cover - older stdlib returned None
            return None
        if when.tzinfo is None:  # `-0000` and the asctime form: HTTP-dates are UTC
            when = when.replace(tzinfo=UTC)
        base = time.time() if now is None else now
        secs = when.timestamp() - base
    if secs != secs or secs in (float("inf"), float("-inf")):
        return None
    return max(0.0, secs)


def retry_hint(resp: httpx.Response, detail: Mapping[str, Any]) -> float | None:
    """The wait a response asks for: its `Retry-After`, else the error
    body's `detail.retry_after_s` (a server that sends only the body field)."""
    raw = resp.headers.get("Retry-After") or detail.get("retry_after_s")
    return None if raw is None else parse_retry_after(str(raw))


def retry_after_from(resp: httpx.Response, detail: Mapping[str, Any] | None = None) -> float:
    """`retry_hint`, bounded: an absent, unparseable or over-cap (60 s) hint
    becomes `DEFAULT_RETRY_AFTER_S`."""
    parsed = retry_hint(resp, detail or {})
    if parsed is None or parsed > DEFAULT_MAX_RETRY_AFTER_S:
        return DEFAULT_RETRY_AFTER_S
    return parsed


TOKEN_FILE = Path("~/.loom/token")


def token_from_file(path: Path | None = None) -> str | None:
    """The token `loom mint-token --save` wrote: the first
    line of `~/.loom/token`, or None when the file is missing, unreadable or
    blank. The last credential source after `api_key=` and `LOOM_API_KEY`;
    never overrides either."""
    target = (path or TOKEN_FILE).expanduser()
    try:
        # A byte order mark an editor saved at the start of the file is no part of the token.
        text = target.read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return None
    token = text.strip().splitlines()[0].strip() if text.strip() else ""
    return token or None


def first_key(*sources: str | None) -> str | None:
    """The first of `sources` that is not empty once stripped, stripped, or None: a key
    source that is empty or only whitespace counts as absent, so the next one is read."""
    for source in sources:
        key = (source or "").strip()
        if key:
            return key
    return None


#: The server bounds the ledger's `consumer` column to this many characters.
CONSUMER_MAX_CHARS = 64


def consumer_label(value: Any) -> str:
    """The `consumer` label as the server stores it: printable,
    stripped, at most 64 characters; '' for None, a blank, or the wire's
    sentinel `"-"`. Used both for the Transport's own label and to decide
    whether a body already names one."""
    if value is None or isinstance(value, bool):
        return ""
    text = "".join(ch for ch in str(value) if ch.isprintable()).strip()
    if text in ("", "-"):
        return ""
    return text[:CONSUMER_MAX_CHARS]


@dataclass
class RateLimit:
    """Last-known X-RateLimit-* values for a path."""

    limit: int
    remaining: int
    reset_s: int


@dataclass
class CallResult:
    """One successful call with the response metadata the server sends:
    `request_id` finds the call in the server's ledger,
    `schema_version` is the wire schema it answered with, `server_timing_ms`
    its own measure of the request, `rate_limit` the `X-RateLimit-*` reading
    on this response (None when the endpoint sends none)."""

    data: dict[str, Any]
    status: int
    request_id: str
    schema_version: str
    server_timing_ms: float | None
    rate_limit: RateLimit | None
    attempts: int
    # The store's one-line advice for this call (`X-Loom-Hint`),
    # None when the server sent none. Logged at INFO once per distinct text.
    hint: str | None = None
    hint_code: str = ""
    # The server answered from its replay of an earlier send of this Idempotency-Key
    # (`X-Idempotent-Replay: true`), not by running the op again.
    replayed: bool = False


@dataclass
class _Call:
    """The call in flight: its policy, and the HTTP attempts it has sent
    across every 429 pacing round (`X-Loom-Retry-Count`, `.attempts`)."""

    policy: RetryPolicy
    sent: int = 0


# The request ids the server keeps as sent; it replaces any other with its own.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _request_id_to_send(op_path: str, request_id: str | None) -> str:
    """The caller's id when the server keeps it as sent, else a new uuid, with a
    warning when the caller's id is replaced. The warning holds no part of the id: the
    caller holds the value it passed."""
    if request_id and _REQUEST_ID.fullmatch(request_id):
        return request_id
    if request_id:
        logger.warning(
            "%s request_id is not 1-64 letters, digits, '.', '_' or '-'; sending a generated id",
            op_path,
        )
    return str(uuid.uuid4())


# Read by `_post_once` (a contextvar so a per-call override is safe under
# concurrent calls and the `_post_once` signature tests stub stays
# four-positional).
_CALL: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("loom_call", default=None)

# A Transport's timeout while its caller set none.
_DEFAULT_TIMEOUT_S = 60.0

# The server never saw these: safe to retry under `retry_connection_errors`.
_CONNECTION_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# The server answered but the response broke off: it may have acted.
_CUT_OFF_ERRORS = (httpx.ReadError, httpx.RemoteProtocolError, httpx.DecodingError)
# Sent, or partly sent, and maybe run (timed out, cut off, broken off): resent only when
# the timeout policy says so (by default, only for an idempotent op that is not read-only,
# so a timed-out `memory.ask` is not run twice).
_MAY_HAVE_RUN = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.WriteError, *_CUT_OFF_ERRORS)
# A retried status may re-run the op, so an op that is not idempotent is retried only on
# an answer that proves the handler never ran: a 408 (the request never fully arrived), a
# refusal the server makes before dispatch, or the refusal of a keyed call whose
# idempotency store did not answer, resent with the same key.
_NEVER_RAN_CODES = frozenset({"AUTH_UNAVAILABLE"})


def _never_ran(err: LoomError) -> bool:
    return (
        err.status == 408
        or err.code in _NEVER_RAN_CODES
        or (
            err.code == "BACKEND_UNAVAILABLE"
            and err.detail.get("reason") == "idempotency_unavailable"
        )
    )


# The statuses an HTTP library answers with a second request, to the address the first
# one's `Location` names. The client follows none: the credential and the body go only
# to the address it was built on. No HTTP library follows a 300, 304, 305 or 306, so
# each is read as an answer.
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def drop_location(response: httpx.Response) -> None:
    """Remove the `Location` header of an answer with a redirect status. The HTTP
    library reads that header once the response hooks ran, to build the request the
    redirect names, and raises for a `Location` it builds none from, with part of it in
    the text. Without the header every redirect reaches `_is_error` as its status."""
    if response.status_code in _REDIRECTS:
        response.headers.pop("location", None)


def _is_error(status: int) -> bool:
    """Whether an answer with `status` is raised and never read as the op's answer: a
    4xx, a 5xx, and a redirect, whose body is not the answer of the address asked."""
    return status >= 400 or status in _REDIRECTS


def _redirect_detail(status: int) -> str:
    """What the error for a redirect says. It holds nothing of the `Location` header,
    the reason phrase or the body, which can name another address."""
    return (
        f"the server answered a redirect (HTTP {status}), which the client does not follow: "
        "set base_url to the address it redirects to"
    )


def _mark_maybe_applied(err: LoomError, *, idempotent: bool) -> None:
    """A 5xx whose body names no `retryable`, on an op that is not idempotent, may follow
    a write the call made (as the server's own rule says), unless its code proves the
    handler never ran: not retryable, whatever its status alone would say."""
    named = isinstance(err.detail.get("retryable"), bool)
    if idempotent or named or err.status < 500 or _never_ran(err):
        return
    _set_sdk_class(err, err.category, False)


def unreachable_error(
    base_url: str, exc: BaseException, *, request_id: str = ""
) -> BackendUnavailable:
    """`BackendUnavailable` for a request that got no complete response:
    `cannot reach <address>: <reason>`, `response from <address> cut off:
    <reason>`, or `no response from <address>: <reason>` for a write that broke
    off or a call that timed out, the address being `base_url` without any
    `user:password@`, query or fragment; `code="NETWORK"`, `status=0`, `request_id`
    the id this SDK sent. The reason is the exception type's name and its text; for
    a request httpx will not build (`httpx.LocalProtocolError`) it is the name alone:
    that text describes the request, headers included, and no part of a request
    belongs in a text that names a server. The httpx exception rides along as
    `__cause__`."""
    shown = server_shown(base_url)
    detail = "" if isinstance(exc, httpx.LocalProtocolError) else str(exc).strip()
    reason = type(exc).__name__ + (f": {detail}" if detail else "")
    if isinstance(exc, _CUT_OFF_ERRORS):
        where = f"response from {shown} cut off"
    elif isinstance(exc, _MAY_HAVE_RUN):
        where = f"no response from {shown}"
    else:
        where = f"cannot reach {shown}"
    err = BackendUnavailable(f"{where}: {reason}")
    err.code = NETWORK_ERROR_CODE
    err.status = 0
    err.request_id = request_id
    err.__cause__ = exc
    if isinstance(exc, _CONNECTION_ERRORS):
        _set_sdk_class(err, "dependency", True)  # the server never saw it
    elif isinstance(exc, httpx.LocalProtocolError):
        _set_sdk_class(err, "input", False)  # a request httpx will not send: the caller's to fix
    return err


# The headers the SDK builds from an argument, by the name it writes them under: the
# refusal of one names that argument.
_ARGUMENT_HEADERS = {"Idempotency-Key": "idempotency_key", "X-Loom-Namespace": "namespace"}

# The header names the HTTP library reads or writes itself, as a refusal lists them: a
# caller's header of one of these names is refused, in any letter case, so the library
# alone sets them on every HTTP version. The SDK writes none of them.
_LIBRARY_HEADERS = (
    "Connection",
    "Content-Length",
    "Expect",
    "Host",
    "Keep-Alive",
    "Proxy-Connection",
    "TE",
    "Transfer-Encoding",
    "Upgrade",
)
_LIBRARY_HEADERS_LOWER = frozenset(name.lower() for name in _LIBRARY_HEADERS)
_LIBRARY_HEADERS_SAID = f"{', '.join(_LIBRARY_HEADERS[:-1])} or {_LIBRARY_HEADERS[-1]}"


def _is_header_value(value: object) -> bool:
    """Whether `value` is a header value a request can carry: printable ASCII text with no
    space at either end, the empty text included. A `bytes` value is read one character a
    byte."""
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    return isinstance(value, str) and _header_text(value) and value == value.strip()


def _not_sent(where: str, fault: str) -> LoomError:
    """The refusal of a request to `where` before anything is sent: `input`, not
    retryable."""
    err = LoomError(f"{where}: not sent: {fault}")
    _set_sdk_class(err, "input", False)
    return err


def check_header_value(where: str, value: object, argument: str) -> None:
    """Raise unless `value`, which the request to `where` carries as a header, is one a
    request can carry. The refusal names `argument`, what the caller passed the value
    as, and holds no part of the value."""
    if not _is_header_value(value):
        raise _not_sent(
            where, f"{argument} must be printable ASCII text with no space at either end"
        )


def replay_key(where: str, value: object, argument: str) -> str:
    """The idempotency key of a call to `where` that names `value`, an id the caller
    passed as `argument` and the body carries as given: the id itself when a header can
    carry it, else `sha256-` and the hex SHA-256 of its UTF-8 bytes, so a repeat of the
    call sends the same key. Raises for a value that is not `str`, and for text UTF-8
    cannot encode (a lone surrogate), which no JSON body carries; the refusal names
    `argument` and holds no part of the value."""
    if not isinstance(value, str):
        raise _not_sent(where, f"{argument} must be text")
    if _is_header_value(value):
        return value
    encoded: bytes | None
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        encoded = None
    # Raised outside the handler, so the refusal has no context: the codec's error holds
    # the text.
    if encoded is None:
        raise _not_sent(where, f"{argument} must be text UTF-8 can encode")
    return "sha256-" + hashlib.sha256(encoded).hexdigest()


def check_headers(where: str, headers: Mapping[Any, Any], source: str) -> None:
    """Raise for the first of `headers` that the request to `where` cannot carry: a name
    that is not an HTTP token, a name the HTTP library keeps for itself in any letter
    case (`_LIBRARY_HEADERS`), or a value that is not printable ASCII text with no space
    at either end, tested in that order. `source` is what the caller passed them as. The
    refusal names it, or the argument a header of the SDK's own is built from, and holds
    no value and no header name but the fixed list of the kept ones: a name a caller
    wrote is caller text as much as a value is. Asked before the HTTP library is handed a
    header, so the answer is the same on every HTTP version."""
    for name, value in headers.items():
        if not is_header_name(name):
            raise _not_sent(where, f"a header name of {source} is not an HTTP token")
        text = name.decode("latin-1") if isinstance(name, bytes) else name
        if text.lower() in _LIBRARY_HEADERS_LOWER:
            raise _not_sent(
                where,
                f"a header name of {source} is one the HTTP library keeps for itself: "
                f"{_LIBRARY_HEADERS_SAID}",
            )
        argument = _ARGUMENT_HEADERS.get(name, f"a header value of {source}")
        check_header_value(where, value, argument)


# The request header that declares session protection; the server reads exactly `v1`.
SESSION_PROTECTION_HEADER = "X-Loom-Session-Protection"


def checked_base_url(base_url: str) -> str:
    """`base_url` without its trailing slashes, as a transport is built on it. Raises
    the `input` `LoomError`, not retryable, that `not_sendable` words for a value
    `sendable` does not take."""
    address = base_url.rstrip("/")
    if not sendable(address):
        bad = LoomError(not_sendable("Transport: base_url", address))
        _set_sdk_class(bad, "input", False)
        raise bad
    return address


class Credential(NamedTuple):
    """What a call sends, and where (`resolve_credential`). `source` names it:
    `login:<profile>`, `api_key`, `LOOM_API_KEY`, `LOOM_CLIENT_ID`, `~/.loom/token`, in a
    command's order (`credentials.command_order`) the path `LOOM_API_KEY_FILE` names or
    the client config file's (`credentials.config_source`), or "" when there is none."""

    server: str
    key: str | None
    auth: StoredLogin | MachineLogin | None
    source: str


def resolve_credential(
    base_url: str | None, api_key: str | None, profile: str | None
) -> Credential:
    """The server and credential a call uses. A `profile` named here is the `loom login`
    session to use, on the server it signed in to: a session stored under an address no
    request goes to is refused with the sign-in to run (`check_stored_address`), and a
    `base_url` given with a profile that holds a session is judged as the transport
    judges it (`checked_base_url`) before it is compared with that server. Otherwise the
    server is `base_url=`, else LOOM_BASE_URL, else localhost, judged the same way
    before a credential is looked up for it, and the credential, first found wins:
    `api_key=`, LOOM_API_KEY, a bot's LOOM_CLIENT_ID (loom.machine), the session of
    LOOM_PROFILE (else `default`) for that server, `~/.loom/token` (what
    `loom mint-token --save` writes); an `api_key=` or a LOOM_API_KEY that is empty or
    only whitespace counts as not given. Inside `credentials.command_order` a `loom`
    command's order applies."""
    if profile:
        server = signed_in_server(profile)
        if server is None:
            raise AuthInvalid(
                f"not signed in (profile {profile!r}); run `{login_command(profile, base_url)}`"
            )
        check_stored_address(profile, server)
        if base_url:
            # The comparison below reads no `user:password@`: the address is judged as
            # given, not as the session's server.
            checked_base_url(base_url)
        if first_key(api_key) or (base_url and not same_server(base_url, server)):
            raise ValueError(
                f"profile {profile!r} is a session for {server_shown(server)}; "
                "pass one or the other"
            )
        return Credential(server, None, StoredLogin(profile, server), f"login:{profile}")
    base_url = base_url or os.environ.get("LOOM_BASE_URL") or DEFAULT_SERVER
    # No bot login is built, no session looked up and no token file read for an address
    # the transport refuses.
    checked_base_url(base_url)
    if key := first_key(api_key):
        return Credential(base_url, key, None, "api_key")
    if key := first_key(os.environ.get("LOOM_API_KEY")):
        return Credential(base_url, key, None, "LOOM_API_KEY")
    if bot := machine_login(base_url):
        return Credential(base_url, None, bot, "LOOM_CLIENT_ID")
    command = in_command_order()
    named = os.environ.get("LOOM_API_KEY_FILE") if command else None
    if named and (key := named_file_token(named)):
        return Credential(base_url, key, None, str(Path(named)))
    if auth := stored_login(base_url):
        return Credential(base_url, None, auth, f"login:{auth.profile}")
    if command and (key := first_key(config_value("token"))):
        return Credential(base_url, key, None, config_source())
    key = None if named else token_from_file()
    return Credential(base_url, key, None, "~/.loom/token" if key else "")


def named_file_token(named: str) -> str | None:
    """The token in the file `LOOM_API_KEY_FILE` names, read as the server package's
    client commands and the plugin hooks read it: the path as written and the whole
    file, stripped; None when it is missing, unreadable or blank."""
    try:
        return Path(named).read_text(encoding="utf-8").strip() or None
    except (OSError, ValueError):
        return None


# How the server's 401 for a request with no bearer token begins (`server.auth.bearer`).
_MISSING_BEARER = "missing bearer token"


def _no_credential(server: str) -> str:
    """What a call refused for sending no credential is told: where a token comes from
    (in a command with `LOOM_API_KEY_FILE` set, the file it names, which held none), or,
    where the default profile holds a session for another server, that session
    (`credentials.held_elsewhere`)."""
    if held := held_elsewhere(server):
        return f"this call sent no token: {held}"
    login = login_command(default_profile(), server)
    named = os.environ.get("LOOM_API_KEY_FILE") if in_command_order() else None
    saved = f"{named} (LOOM_API_KEY_FILE)" if named else "~/.loom/token"
    return f"this call sent no token: set LOOM_API_KEY, run `{login}`, or save a token in {saved}"


class Transport:
    """One Transport per Agent. Owns an httpx AsyncClient with HTTP/2 + pool.

    When `pacing=True` (the default), the transport reads
    `X-RateLimit-*` response headers and pre-emptively sleeps one refill tick
    before the next call when the remaining budget for that path is at floor,
    and a 429 that still arrives is retried after the server's `Retry-After`
    until `ratelimit_max_wait_s` of waiting has been spent on that one call
    (each sleep capped at `_MAX_PACING_SLEEP_S`), then surfaces as
    `RateLimited`. A client that fires bursts without reading the hint sees
    a large share of its calls rejected. `pacing=False` restores the
    immediate `RateLimited` for callers that schedule retries themselves.

    `declare_session_protection=True` sends `X-Loom-Session-Protection: v1` with every
    request: the promise that text of a private source reaches nothing this client
    sends later on its own. It needs the `session_protection` capsule that keeps the
    promise; a capsule without the option sends no declaration.
    """

    # Cap a single pre-flight sleep so a long Reset can't stall a caller forever.
    _MAX_PACING_SLEEP_S = 5.0
    # Total 429 waiting one call may spend before RateLimited surfaces.
    DEFAULT_RATELIMIT_MAX_WAIT_S = 15.0

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout_s: float | None = None,
        *,
        pacing: bool = True,
        ratelimit_max_wait_s: float | None = None,
        retry: RetryPolicy | dict[str, Any] | None = None,
        consumer: str = "",
        auth: StoredLogin | MachineLogin | None = None,
        session_protection: SessionProtection | None = None,
        declare_session_protection: bool = False,
        key_source: str = "api_key",
    ) -> None:
        # Refused when built, not on the first call. `key_source` names where `api_key`
        # came from (`Credential.source`) in a refusal of it.
        self._base_url = checked_base_url(base_url)
        if declare_session_protection and session_protection is None:
            # The declaration promises what only a capsule enforces.
            bad = LoomError(
                "Transport: declare_session_protection needs a session_protection capsule"
            )
            _set_sdk_class(bad, "input", False)
            raise bad
        #: The consumer this process speaks for. Stamped into every body that
        #: names none (the ledger's `consumer` column); '' sends nothing and
        #: leaves every payload unchanged.
        self.consumer: str = consumer_label(consumer)
        #: The retry policy; `post(..., retry=)` overrides per call.
        self.retry: RetryPolicy = coerce_policy(retry, DEFAULT_RETRY_POLICY)
        # A blank or whitespace credential is no credential (an exported but
        # empty LOOM_API_KEY must not send `Bearer ` and confuse the 401).
        api_key = first_key(api_key)
        if api_key and not _header_text(api_key):
            # Refused when built, so no request is built on it; the refusal holds no
            # part of the key.
            bad = LoomError(
                f"Transport: {key_source} must be printable ASCII: it holds a line break or "
                "another character outside printable ASCII"
            )
            _set_sdk_class(bad, "input", False)
            raise bad
        # `auth` (a `loom login` profile) sends and refreshes its own token.
        self._auth = auth
        self.session_protection = session_protection
        if auth is not None:
            self._key_hint = f"login:{auth.profile}"
        else:
            self._key_hint = redact_secret(api_key) if api_key else "none"
        # A call that sends no credential: its 401 says where one comes from.
        self._anonymous = auth is None and not api_key
        # The credential lives in the httpx client's header set only; this
        # object's attributes and repr never carry it.
        self._hints_seen: set[str] = set()
        self._ident_headers: dict[str, str] = {
            "User-Agent": SDK_IDENT,
            "X-Loom-SDK": SDK_IDENT,
            "X-Loom-Runtime": runtime_ident(),
        }
        # None: 60 s, and an op that declares a longer timeout waits that long for its
        # answer.
        self._timeout_set = timeout_s is not None
        self._timeout_s = _DEFAULT_TIMEOUT_S if timeout_s is None else float(timeout_s)
        defaults = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        if declare_session_protection:
            # A client default, so operation posts, raw requests, uploads and streams all
            # carry the declaration.
            defaults[SESSION_PROTECTION_HEADER] = "v1"
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout_s,
            http2=True,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
            headers=defaults,
            auth=auth,
            event_hooks={"request": [self._before_dispatch], "response": [self._before_response]},
        )
        self._pacing = pacing
        self._ratelimit_max_wait_s = float(
            self.DEFAULT_RATELIMIT_MAX_WAIT_S
            if ratelimit_max_wait_s is None
            else max(0.0, ratelimit_max_wait_s)
        )
        self._rate_state: dict[str, RateLimit] = {}
        # An optional `async (op_path, payload) -> headers`
        # hook run before every POST; the ambient run uses it to stamp writes
        # and to label calls with `X-Loom-Run-Id`. None = no hook.
        self.before_post: Callable[[str, dict[str, Any]], Awaitable[dict[str, str]]] | None = None

    async def _before_dispatch(self, request: httpx.Request) -> None:
        # httpx invokes this after authentication and on each replay.
        require_automatic_allowed(self.session_protection)
        if has_protection(self.session_protection) and (
            "text/event-stream" in request.headers.get("Accept", "").lower()
            or request.url.path == "/v1/assistant/chat/completions"
        ):
            request.headers["Accept-Encoding"] = "identity"

    async def _before_response(self, response: httpx.Response) -> None:
        # Before the HTTP library looks for the request a redirect names.
        drop_location(response)
        roots = response_roots(self.session_protection)
        if not roots:
            return
        content_type = response.headers.get("content-type", "").lower()
        if _is_error(response.status_code) or "json" in content_type:
            with observation_scope(roots):
                try:
                    await response.aread()
                except BaseException:
                    # An interrupted envelope cannot establish absence of private metadata.
                    with contextlib.suppress(SessionProtectionUnavailable):
                        refuse_response(self.session_protection)
                    raise
                self._observe_json(response)
        elif "text/event-stream" in content_type:
            protect_event_stream(response, roots)

    def _observe_json(self, response: httpx.Response) -> Any:
        if "_loom_observed_json" not in response.extensions:
            try:
                decoded = (
                    {}
                    if not response.content and response.status_code in {204, 304}
                    else decode_answer(response.content)
                )
            except (ValueError, RecursionError):
                # The parser's error holds the body, so the refusal is raised after this
                # clause and carries no cause.
                decoded = None
            if not isinstance(decoded, dict):
                refuse_response(self.session_protection)
            observe_response(decoded, self.session_protection)
            response.extensions["_loom_observed_json"] = decoded
        return response.extensions["_loom_observed_json"]

    def _response_object(
        self, path: str, response: httpx.Response, request_id: str
    ) -> dict[str, Any]:
        if has_protection(self.session_protection):
            body = self._observe_json(response)
            if not isinstance(body, dict):
                refuse_response(self.session_protection)
            return body
        return _json_object(path, response, request_id)

    @property
    def pacing(self) -> bool:
        return self._pacing

    def with_consumer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The body as it goes out: the Transport's `consumer`
        added when one is set and the body names none (absent, None, '' or
        `"-"`). A body that names its own consumer wins; with no Transport
        consumer the payload is returned untouched, so a caller that sets
        nothing sends byte-for-byte what it sent before."""
        if not self.consumer or consumer_label(payload.get("consumer")):
            return payload
        return {**payload, "consumer": self.consumer}

    @staticmethod
    def without_empty_namespace(payload: dict[str, Any]) -> dict[str, Any]:
        """The body without a `namespace` of "": an Agent built with none leaves it
        to the server, which a single-user server fills on the ops it lists, for a
        call with no token. Any other op that requires a namespace refuses it as
        missing, rather than reading the empty namespace; one where it is optional
        runs without it."""
        if payload.get("namespace") != "":
            return payload
        return {k: v for k, v in payload.items() if k != "namespace"}

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def has_credential(self) -> bool:
        """Whether an `Authorization` header goes out with every request."""
        return self._auth is not None or "Authorization" in self._client.headers

    def token_claims(self) -> TokenClaims | None:
        """The bearer token's payload (org, namespaces, roles, ns_roles),
        decoded, not verified; None without a JWT."""
        if self._auth is not None:
            return decode_token_claims(self._auth.current_token() or None)
        auth = self._client.headers.get("Authorization", "")
        return decode_token_claims(auth[7:] if auth.startswith("Bearer ") else None)

    def rate_limit(self, op_path: str) -> RateLimit | None:
        """The last `X-RateLimit-*` reading for an op path, if any."""
        return self._rate_state.get(op_path)

    def __repr__(self) -> str:
        return (
            f"Transport(base_url={server_shown(self._base_url)!r}, api_key={self._key_hint}, "
            f"timeout_s={self._timeout_s:g}, pacing={self._pacing}, "
            f"retry={self.retry.max_attempts} attempts, sdk={SDK_IDENT!r})"
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _record_rate_state(self, op_path: str, resp: httpx.Response) -> None:
        try:
            limit = int(resp.headers["X-RateLimit-Limit"])
            remaining = int(resp.headers["X-RateLimit-Remaining"])
            reset_s = int(resp.headers["X-RateLimit-Reset"])
        except (KeyError, ValueError):
            return  # endpoint didn't emit rate-limit headers
        self._rate_state[op_path] = RateLimit(limit, remaining, reset_s)

    def _pace_sleep_s(self, op_path: str) -> float:
        """Return how long to sleep before the next request on this path."""
        state = self._rate_state.get(op_path)
        if state is None or state.remaining >= 1:
            return 0.0
        # One refill tick: reset_s / limit. e.g. limit=10, reset=5 → 0.5s.
        per_token = max(0.0, state.reset_s / max(state.limit, 1))
        return min(per_token, self._MAX_PACING_SLEEP_S)

    def _require_path(self, path: str) -> None:
        """Raise `ValueError` for a route that is not a path on this server: the
        credential goes nowhere else. The text repeats the route as `path_shown` shows
        it."""
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError(f"not a path on {server_shown(self._base_url)}: {path_shown(path)}")

    async def post(
        self,
        op_path: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        *,
        timeout_s: float | None = None,
        retry: RetryPolicy | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST to /v1/{op} and return the decoded body; see `post_with_meta`, also for
        the `op_path` and the `idempotency_key` it refuses before anything is sent."""
        result = await self.post_with_meta(
            op_path, payload, idempotency_key, timeout_s=timeout_s, retry=retry
        )
        return result.data

    def _rate_limit_wait(
        self, e: RateLimited, waited_s: float, path: str, request_id: str
    ) -> float:
        """How long to wait before resending a call a 429 refused, or 0 to raise:
        the server's hint, each sleep capped and the call's total bounded, so a
        glacial refill surfaces instead of stalling."""
        if not self._pacing:
            logger.error("%s 429 rate limited; pacing off (rid=%s)", path, request_id)
            return 0.0
        budget_left = self._ratelimit_max_wait_s - waited_s
        if budget_left <= 0:
            logger.error(
                "%s 429 rate limited; %.1f s pacing budget spent (rid=%s)",
                path,
                self._ratelimit_max_wait_s,
                request_id,
            )
            return 0.0
        wait = min(max(float(e.retry_after_s), 0.0), self._MAX_PACING_SLEEP_S, budget_left)
        if wait > 0:
            logger.warning("%s 429 rate limited; waiting %.2f s (rid=%s)", path, wait, request_id)
        return wait

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        """One request to a route outside the op registry (`/v1/me/...`,
        `/v1/admin/...`, `/v1/health`, `/v1/knowledge.upload`): the body goes as
        given (`json`, or `content` as raw bytes), with no identity or consumer
        added. It is not retried, but for a 429, which the server answers before
        doing anything, it is resent after the server's hint as an op is (see
        `Transport`). Raises the typed error for a 4xx/5xx and for a redirect, which
        is not followed; returns the response for the caller to read. `path` is a path
        on this server: the credential goes nowhere else."""
        require_automatic_allowed(self.session_protection)
        roots = response_roots(self.session_protection)
        automatic = automatic_roots(self.session_protection)
        self._require_path(path)
        request_id = str(uuid.uuid4())
        headers = {**self._ident_headers, "X-Request-Id": request_id}
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        waited_s = 0.0
        while True:
            try:
                with automatic_for(automatic), observation_scope(roots):
                    resp = await self._client.request(
                        method, path, json=json, params=params, content=content, headers=headers
                    )
            except httpx.RequestError as e:
                raise unreachable_error(self.base_url, e, request_id=request_id) from e
            if not _is_error(resp.status_code):
                return resp
            error = self._error_for(path, resp, resp.headers.get("X-Request-Id") or request_id)
            wait = (
                self._rate_limit_wait(error, waited_s, path, request_id)
                if isinstance(error, RateLimited)
                else 0.0
            )
            if wait <= 0:
                raise error
            await asyncio.sleep(wait)
            waited_s += wait

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
    ) -> dict[str, Any]:
        """`request`, decoded: the JSON object the route answers."""
        roots = response_roots(self.session_protection)
        automatic = automatic_roots(self.session_protection)
        with automatic_for(automatic), observation_scope(roots):
            resp = await self.request(method, path, json=json, params=params, content=content)
            return self._response_object(path, resp, resp.headers.get("X-Request-Id", ""))

    @contextlib.asynccontextmanager
    async def stream(
        self,
        path: str,
        *,
        json: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        read_timeout_s: float | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """One streamed POST to a route outside the op registry (the assistant's chat):
        the open response once the server answered 2xx, for the caller to read as it
        arrives. It is not resent after a 429 or a failure: a streamed answer runs
        once. A stored login's 401 is sent once more with a fresh token, as a call's
        is: the server refuses it before the answer starts.
        Raises the typed error for a 4xx/5xx and for a redirect, which is not
        followed, and `unreachable_error` for a connection that fails before or while
        the body is read. `read_timeout_s` bounds each read (default: the transport's
        timeout). A `path` that is not a path on this server raises `ValueError`, and a
        header of `headers` that a request cannot carry raises the `input` `LoomError`
        of `check_headers`; nothing is sent for either."""
        require_automatic_allowed(self.session_protection)
        roots = response_roots(self.session_protection)
        automatic = automatic_roots(self.session_protection)
        self._require_path(path)
        check_headers(path, headers or {}, "headers")
        request_id = str(uuid.uuid4())
        sent = {
            **self._ident_headers,
            **(headers or {}),
            "Accept": "text/event-stream",
            "X-Request-Id": request_id,
        }
        if roots:
            sent["Accept-Encoding"] = "identity"
        timeout = httpx.Timeout(self._timeout_s, read=read_timeout_s or self._timeout_s)
        try:
            async with contextlib.AsyncExitStack() as stack:
                with automatic_for(automatic), observation_scope(roots):
                    resp = await stack.enter_async_context(
                        self._client.stream(
                            "POST", path, json=dict(json), headers=sent, timeout=timeout
                        )
                    )
                if _is_error(resp.status_code):
                    await resp.aread()
                    raise self._error_for(
                        path, resp, resp.headers.get("X-Request-Id") or request_id
                    )
                with observation_scope(roots):
                    protect_event_stream(resp, response_roots(self.session_protection))
                yield resp
        except httpx.RequestError as e:
            raise unreachable_error(self.base_url, e, request_id=request_id) from e

    async def post_with_meta(
        self,
        op_path: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        *,
        timeout_s: float | None = None,
        request_id: str | None = None,
        retry: RetryPolicy | dict[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> CallResult:
        """POST to /v1/{op} with retries on 5xx/429; return body and metadata.

        Args:
            op_path: Operation path appended to the base URL: a path on this
                server, starting with one `/`.
            payload: JSON request body.
            idempotency_key: Sent as the Idempotency-Key header; when omitted,
                a UUID is generated for any op but a read-only one (the server
                ignores it on an op of kind `no replay`). Printable ASCII text
                with no space at either end.
            timeout_s: Per-call override of the Transport's timeout. With
                neither set, an op that declares a longer timeout
                (`OpSpec.client_timeout_s`) waits that long for its answer;
                its connect keeps the default.
            request_id: Sent as `X-Request-Id` when it is 1 to 64 letters,
                digits, `.`, `_` or `-`, the form the server keeps; a UUID
                is sent instead when it is omitted or of another form. The
                server echoes the id, the log lines name it, and every
                `LoomError` of a request this call sent carries it as
                `.request_id`.
            retry: A `RetryPolicy` or a dict of its fields overriding the
                Transport's policy for this call (`{"max_attempts": 1}`
                disables retries).
            extra_headers: More request headers for this call, for example
                `X-Loom-Run-Id`, which labels the call with a run. Each name is
                an HTTP token and each value printable ASCII text with no space
                at either end, in `str` or in `bytes`. No name is one the HTTP
                library keeps for itself (`Host`, `Connection`, `Content-Length`
                and the rest of `_LIBRARY_HEADERS`), in any letter case.

        Returns:
            A `CallResult`: the decoded JSON body plus the request id, the
            server's schema version, its timing and rate-limit reading.

        Raises:
            ValueError: `op_path` is not a path on this server. Nothing is sent.
            RateLimited: On a 429 past the pacing budget (see `Transport`).
            NotAppliedError: On a 2xx answer that shows a field the payload sent
                was not applied (`OlderReplicaError` for `expected_revision`).
            LoomError: Any other failure, after the policy's retries. An
                `idempotency_key` or a header of `extra_headers` that a request
                cannot carry is refused before the `before_post` hook runs and
                before anything is sent, and a header the hook returns when it
                returns (`check_headers`): `input`, not retryable, naming the
                argument to fix and holding no header name a caller wrote and no
                value.
        """
        require_automatic_allowed(self.session_protection)
        roots = response_roots(self.session_protection)
        automatic = automatic_roots(self.session_protection)
        self._require_path(op_path)
        headers: dict[str, str] = dict(extra_headers or {})
        if idempotency_key is None and _replayed(op_path):
            idempotency_key = str(uuid.uuid4())
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        check_headers(op_path, headers, "extra_headers")
        headers["X-Request-Id"] = _request_id_to_send(op_path, request_id)
        payload = self.without_empty_namespace(self.with_consumer(payload))
        if self.before_post is not None:
            with automatic_for(automatic), observation_scope(roots):
                extra = await self.before_post(op_path, payload)
            check_headers(op_path, extra or {}, "the before_post hook")
            # A header the caller passed for this call wins over the hook's.
            for _k, _v in (extra or {}).items():
                headers.setdefault(_k, _v)
        # A RunScope labels every call with its run through the header, and
        # takes the run_id it injects off a recall read's body, where it would
        # be a filter that empties the result (works with or without an
        # ambient run). Import here to avoid a cycle.
        from loom.run import scope_label

        for _k, _v in scope_label(op_path, payload).items():
            headers.setdefault(_k, _v)

        if self._pacing:
            wait = self._pace_sleep_s(op_path)
            if wait > 0:
                await asyncio.sleep(wait)

        call = _Call(coerce_policy(retry, self.retry))
        started = time.monotonic()
        waited_s = 0.0
        while True:
            token = _CALL.set(call)
            try:
                with automatic_for(automatic), observation_scope(roots):
                    out = await self._post_once(op_path, payload, headers, timeout_s)
            except RateLimited as e:
                wait = self._rate_limit_wait(e, waited_s, op_path, headers["X-Request-Id"])
                if wait <= 0:
                    raise
                await asyncio.sleep(wait)
                waited_s += wait
            except LoomError as e:
                logger.error(
                    "%s failed after %.0f ms: %s %s (rid=%s)",
                    op_path,
                    (time.monotonic() - started) * 1000,
                    type(e).__name__,
                    e.code,
                    headers["X-Request-Id"],
                )
                raise
            else:
                # Tests and subclasses may stub `_post_once` with a bare body.
                if isinstance(out, CallResult):
                    return out
                return CallResult(
                    data=out,
                    status=200,
                    request_id=headers["X-Request-Id"],
                    schema_version="",
                    server_timing_ms=None,
                    rate_limit=None,
                    attempts=1,
                )
            finally:
                _CALL.reset(token)

    def _timeout_kwargs(self, op_path: str, timeout_s: float | None) -> dict[str, Any]:
        """The attempt's `timeout` request argument: the caller's, for every phase; else,
        while the constructor set none, the op's declared one for the read alone (the
        handler may take that long; a connect still fails at the default); else none,
        for the client's own."""
        if timeout_s is not None:
            return {"timeout": httpx.Timeout(timeout_s)}
        if not self._timeout_set and (declared := _declared_timeout_s(op_path)):
            return {"timeout": httpx.Timeout(self._timeout_s, read=declared)}
        return {}

    def _log_attempt(
        self,
        op_path: str,
        attempt: int,
        policy: RetryPolicy,
        request_kwargs: dict[str, Any],
        sent: dict[str, str],
    ) -> None:
        """The debug line of one attempt. Its copy of the headers is built only when the
        line is written."""
        if not logger.isEnabledFor(logging.DEBUG):
            return
        logger.debug(
            "%s attempt %d/%d timeout %s headers %s",
            op_path,
            attempt,
            policy.max_attempts,
            request_kwargs["timeout"].read if request_kwargs else self._timeout_s,
            redact_headers({**dict(self._client.headers), **sent}),
        )

    async def _post_once(
        self,
        op_path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout_s: float | None = None,
    ) -> Any:
        """The attempt loop for one pacing round of the call `post_with_meta`
        set in `_CALL` (what is retried: `loom.retry`). A 429 raises
        `RateLimited` for the pacing loop in `post_with_meta`."""
        call = _CALL.get() or _Call(self.retry)
        policy = call.policy
        request_kwargs = self._timeout_kwargs(op_path, timeout_s)
        request_id = headers.get("X-Request-Id", "")
        idempotent = _op_is_idempotent(op_path)
        # Keyed and idempotent: the server answers a resend with its first answer, or runs an
        # op of kind `idempotent, no replay` again.
        resendable = idempotent and _replayed(op_path)
        slept_s = 0.0
        attempt = 0
        while True:
            attempt += 1
            call.sent += 1
            sent = {**self._ident_headers, **headers, "X-Loom-Retry-Count": str(call.sent - 1)}
            self._log_attempt(op_path, attempt, policy, request_kwargs, sent)
            t0 = time.monotonic()
            try:
                resp = await self._client.post(
                    op_path, json=payload, headers=sent, **request_kwargs
                )
            except _CONNECTION_ERRORS as e:
                slept_s += await self._retry_or_raise(
                    op_path,
                    policy,
                    attempt,
                    slept_s,
                    allowed=policy.retry_connection_errors,
                    why=f"connection failed: {type(e).__name__}",
                    request_id=request_id,
                    error=unreachable_error(self.base_url, e, request_id=request_id),
                )
                continue
            except BackendUnavailable as e:
                # The token provider (the auth flow) could not get a token: the
                # op did not run (at most a 401 came back before a fresh token
                # was asked for), so it is retried as a connection failure.
                call.sent -= 1
                slept_s += await self._retry_or_raise(
                    op_path,
                    policy,
                    attempt,
                    slept_s,
                    allowed=policy.retry_connection_errors,
                    why=f"token unavailable: {e}",
                    request_id=request_id,
                    error=e,
                )
                continue
            except _MAY_HAVE_RUN as e:
                lost = unreachable_error(self.base_url, e, request_id=request_id)
                _set_sdk_class(lost, "dependency", idempotent)
                slept_s += await self._retry_or_raise(
                    op_path,
                    policy,
                    attempt,
                    slept_s,
                    allowed=policy.retries_timeout(idempotent=resendable),
                    why=f"no complete response ({type(e).__name__})",
                    request_id=request_id,
                    error=lost,
                )
                continue
            except httpx.RequestError as e:
                raise unreachable_error(self.base_url, e, request_id=request_id) from e
            elapsed_ms = (time.monotonic() - t0) * 1000
            self._record_rate_state(op_path, resp)
            echoed = resp.headers.get("X-Request-Id") or request_id
            if _is_error(resp.status_code):
                err = self._error_for(op_path, resp, echoed)
                allowed = (
                    resp.status_code != 429
                    and policy.retries_status(resp.status_code)
                    and err.code not in _NEVER_RETRIED
                    # Only the server's `configuration` class stops a resend; `retryable: false`
                    # alone does not (an INTERNAL_ERROR on an idempotent op is worth one).
                    and err.detail.get("category") != "configuration"
                    and (idempotent or _never_ran(err))
                )
                delay = self._retry_delay(
                    op_path,
                    policy,
                    attempt,
                    slept_s,
                    allowed=allowed,
                    hint=retry_hint(resp, err.detail),
                )
                if delay is None:
                    _mark_maybe_applied(err, idempotent=idempotent)
                    raise err
                why = f"{resp.status_code} {err.code}"
                slept_s += await self._backoff(op_path, policy, attempt, delay, why, echoed)
                continue
            result = self._result(op_path, resp, echoed, call.sent, elapsed_ms)
            _require_coverage(op_path, payload, result.data, echoed)
            check_applied(
                op_path.rsplit("/", 1)[-1],
                payload,
                result.data,
                # What httpx sent: the client's headers, `extra_headers` and the hook's.
                headers=resp.request.headers,
                request_id=echoed,
                status=result.status,
            )
            return result

    def _result(
        self, op_path: str, resp: httpx.Response, echoed: str, attempt: int, elapsed_ms: float
    ) -> CallResult:
        """The `CallResult` of a 2xx response, its hint logged once per text."""
        body = self._response_object(op_path, resp, echoed)
        logger.info(
            "%s %d %.0f ms attempts=%d rid=%s",
            op_path,
            resp.status_code,
            elapsed_ms,
            attempt,
            echoed,
        )
        hint = resp.headers.get("X-Loom-Hint") or None
        if hint and hint not in self._hints_seen:
            # The store mentors the agent; a bot with no
            # pack to render still sees the advice in its own log.
            self._hints_seen.add(hint)
            logger.info(
                "loom hint (%s) on %s: %s",
                resp.headers.get("X-Loom-Hint-Code", ""),
                op_path,
                hint,
            )
        return CallResult(
            data=body,
            status=resp.status_code,
            request_id=echoed,
            schema_version=resp.headers.get("X-Schema-Version", ""),
            server_timing_ms=app_duration_ms(resp.headers.get("Server-Timing")),
            rate_limit=self._rate_state.get(op_path),
            attempts=attempt,
            hint=hint,
            hint_code=resp.headers.get("X-Loom-Hint-Code", ""),
            replayed=resp.headers.get("X-Idempotent-Replay") == "true",
        )

    @staticmethod
    def _retry_delay(
        op_path: str,
        policy: RetryPolicy,
        attempt: int,
        slept_s: float,
        *,
        allowed: bool,
        hint: float | None = None,
    ) -> float | None:
        """Seconds to sleep before the next attempt, or None to stop: the
        policy forbids this kind of failure, the attempts are spent, or the
        delay would overrun the total backoff budget. The server's `hint`
        (`retry_hint`) replaces the backoff when the policy respects it and it
        is within `max_retry_after_s`."""
        if not allowed or attempt >= policy.max_attempts:
            return None
        delay = policy.backoff_for(attempt)
        if hint is not None and policy.respect_retry_after and hint <= policy.max_retry_after_s:
            delay = hint
        if slept_s + delay > policy.total_backoff_budget_s:
            logger.warning(
                "%s: backoff budget of %.1f s spent; giving up",
                op_path,
                policy.total_backoff_budget_s,
            )
            return None
        return delay

    async def _retry_or_raise(
        self,
        op_path: str,
        policy: RetryPolicy,
        attempt: int,
        slept_s: float,
        *,
        allowed: bool,
        why: str,
        request_id: str,
        error: BaseException,
    ) -> float:
        """Sleep before the next attempt of a request that got no response and
        return the seconds slept; raise `error` when the policy stops
        (`_retry_delay`). `error` keeps its own `__cause__`: the httpx error
        `unreachable_error` attaches, or what the token provider raised from."""
        delay = self._retry_delay(op_path, policy, attempt, slept_s, allowed=allowed)
        if delay is None:
            raise error
        return await self._backoff(op_path, policy, attempt, delay, why, request_id)

    @staticmethod
    async def _backoff(
        op_path: str, policy: RetryPolicy, attempt: int, delay: float, why: str, request_id: str
    ) -> float:
        """Log the retry and sleep `delay`; returns it for the budget."""
        logger.warning(
            "%s attempt %d/%d %s; retrying in %.2f s (rid=%s)",
            op_path,
            attempt,
            policy.max_attempts,
            why,
            delay,
            request_id,
        )
        await asyncio.sleep(delay)
        return delay

    def _error_for(self, op_path: str, resp: httpx.Response, request_id: str) -> LoomError:
        """The exception for an answer `_is_error` raises (`from_response`), with the
        request id and the server's bounded retry hint. A redirect's is built from
        `_redirect_detail` in place of its body. The server's missing-bearer 401 to a call
        that sent no credential says, in place of its line, where one comes from
        (`_no_credential`); any other 401 refused a token a proxy added, and keeps it."""
        body: object
        if resp.status_code in _REDIRECTS:
            body = {"detail": _redirect_detail(resp.status_code)}
        else:
            try:
                body = resp.json()
            except ValueError:  # a text or HTML error page
                body = resp.text
        detail = body.get("detail") if isinstance(body, dict) else None
        if (
            resp.status_code == 401
            and self._anonymous
            and isinstance(detail, dict)
            and str(detail.get("message", "")).startswith(_MISSING_BEARER)
        ):
            body = {"detail": {**detail, "message": _no_credential(self._base_url)}}
        err = from_response(body, resp.status_code, request_id=request_id)
        if hasattr(err, "retry_after_s"):
            err.retry_after_s = retry_after_from(resp, err.detail)
        return err


def _json_object(op_path: str, resp: httpx.Response, request_id: str) -> dict[str, Any]:
    """A 2xx body: `{}` when empty, else it must be a JSON object; anything
    else is `LoomError(code=INVALID_RESPONSE)` quoting its first 200
    characters."""
    if not resp.content:
        return {}
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        return body
    err = LoomError(
        f"{op_path}: HTTP {resp.status_code} response is not a JSON object "
        f"({len(resp.content)} bytes): {resp.text[:200]!r}"
    )
    err.code = INVALID_RESPONSE_CODE
    err.status = resp.status_code
    err.request_id = request_id
    err.detail = {"message": resp.text[:200]}
    raise err


def _require_coverage(
    op_path: str, payload: Mapping[str, Any], body: Mapping[str, Any], request_id: str
) -> None:
    """Raise `PastTimeNotAnswered` when the request asked the op for another time and
    the answer has no past-time coverage block, one whose `clock` is set: a server that
    did not read the time field served today's state. Some ops answer a present-time
    block on every request, so the block alone proves nothing. An op whose answer never
    carries the block is not checked."""
    from loom.ops import PAST_TIME_OPS  # generated; imported lazily to keep import time low

    fields, block = PAST_TIME_OPS.get(op_path.rsplit("/", 1)[-1], ((), ""))
    sent = tuple(f for f in fields if payload.get(f) is not None)
    answered = body.get(block)
    if not sent or (isinstance(answered, Mapping) and answered.get("clock") is not None):
        return
    err = PastTimeNotAnswered(
        f"{op_path} was sent {', '.join(sent)} and its answer carries no {block} for that "
        "time: the server that answered did not read the time field and served today's "
        "state. Send the request again; during a rolling upgrade an older build answers "
        "this way.",
        sent,
    )
    err.request_id = request_id
    raise err


def _replayed(op_path: str) -> bool:
    """Whether this SDK keys a call of the op behind `/v1/<op>`: any but a read-only one
    (an op this SDK does not know included). The server keeps no answer of an op of kind
    `no replay` and ignores its key."""
    from loom.ops import spec  # generated; imported lazily to keep import time low

    s = spec(op_path.rsplit("/", 1)[-1])
    return s is None or not s.read_only


def _declared_timeout_s(op_path: str) -> float:
    """The attempt timeout the op behind `/v1/<op>` declares, 0 for none."""
    from loom.ops import spec  # generated; imported lazily to keep import time low

    s = spec(op_path.rsplit("/", 1)[-1])
    return float(s.client_timeout_s) if s is not None else 0.0


def _op_is_idempotent(op_path: str) -> bool:
    """Whether the registry marks the op behind `/v1/<op>` idempotent."""
    from loom.ops import spec  # generated; imported lazily to keep import time low

    name = op_path.rsplit("/", 1)[-1]
    s = spec(name)
    return bool(s is not None and s.idempotent)


def app_duration_ms(server_timing: str | None) -> float | None:
    """The `dur` of the `app` metric in a `Server-Timing` header (the
    server's own measure of the request), or None when absent."""
    for metric in (server_timing or "").split(","):
        name, *params = (p.strip() for p in metric.split(";"))
        if name != "app":
            continue
        for param in params:
            key, _, value = param.partition("=")
            if key.strip() == "dur":
                try:
                    return float(value)
                except ValueError:
                    return None
    return None
