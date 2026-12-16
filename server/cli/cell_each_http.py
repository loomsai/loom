"""Serial same-origin cell administration without ambient server credentials."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import ssl
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from server.cli import cell_each_state as history
from server.core.cell_identity import is_cell_name, is_identity, is_thumbprint
from server.core.strict_json import decode_json

if TYPE_CHECKING:
    import httpx

    from server.cli.cell_each import Command

# The cell's envelope, mirrored here because the coordinator loads no server
# configuration: MAX_RESPONSE_BYTES and ACTION_TIMEOUT_S in
# server/insights/app/cell_admin_routes.py, TOKEN_FLOOR_S in
# server/insights/app/cell_admin_auth.py and MIN_TOKEN_TTL in server/auth/machines.py;
# MAX_BODY_BYTES in server/insights/api/models_cell_admin.py is cell_each_state.BODY_BYTES.
_ACTION_LIMIT = 2 * 1024 * 1024  # not a setting: a cell reporting a larger one refuses
_ACTION_TIMEOUT_S = 30  # not a setting: a cell reporting a larger one refuses
_ACTION_WAIT_S = _ACTION_TIMEOUT_S + 5.0  # not a setting: the action's time and the round trip
# The cell refuses a token with less than _ACTION_WAIT_S left when the action arrives, so
# the coordinator dispatches only with this much more left, for the request's travel.
_DISPATCH_MARGIN_S = 5.0  # not a setting: a fixed allowance for the request to arrive
# The time an action needs left when it is dispatched, on its token and on the run.
DISPATCH_NEEDS_S = _ACTION_WAIT_S + _DISPATCH_MARGIN_S  # not a setting: derived from both
# The lifetime a bot's token request asks for: MIN_TOKEN_TTL in server/auth/machines.py,
# which a cell's bot, allowed at least that, is issued in full.
TOKEN_LIFETIME_S = 60  # not a setting: the shortest lifetime the server issues
_BODY_LIMIT = history.BODY_BYTES  # _capability refuses a cell reporting a smaller one
_CAPABILITIES_LIMIT = 65536  # not a setting: a capabilities answer is far smaller
# Read rows print only when they carry these fields; newer cells may add more.
_READ_ROWS = {
    "settings_list": ("settings", {"name", "value", "source"}),
    "settings_history": ("changes", {"ts", "actor", "name"}),
    "signing_keys_list": ("keys", {"kid", "algorithm", "activate_at", "retired_at"}),
    "blacklist_global_list": ("rows", {"pattern_id", "pattern", "pattern_type", "created_at"}),
}
_THUMBPRINT_MEMBERS = {
    "EC": ("crv", "kty", "x", "y"),
    "RSA": ("e", "kty", "n"),
    "OKP": ("crv", "kty", "x"),
}
_REFUSAL_CODES = {
    "automation_required",
    "browser_refused",
    "security_unavailable",
    "short_token_required",
    "cell_unavailable",
    "cell_identity_changed",
    "automation_unprovisioned",
    "automation_identity_changed",
    "automation_key_changed",
    "automation_revoked",
    "invalid_arguments",
}


class Refused(ValueError):
    """A locally diagnosed input, identity or preflight failure."""


class RateLimited(Refused):
    """A 429 answer: the call was refused before any work and may be run again later."""


class Unready(Refused):
    """The router's census names a cell that `loom cell automation` has not provisioned,
    or one that is not serving and enforced; the message names the cell and the next step."""


def _refuse() -> Refused:
    return Refused("Cell administration refused")


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _refuse() from None


def _object(raw: bytes) -> dict[str, Any]:
    try:
        value = decode_json(raw.decode("utf-8"))
    except ValueError:
        raise _refuse() from None
    if type(value) is not dict:
        raise _refuse()
    pending: list[Any] = [value]
    while pending:
        item = pending.pop()
        if type(item) is str:
            try:
                item.encode("utf-8")
            except UnicodeError:
                raise _refuse() from None
        elif type(item) is list:
            pending.extend(item)
        elif type(item) is dict:
            pending.extend(item.keys())
            pending.extend(item.values())
    return value


def known_version(value: Any) -> bool:
    return type(value) is int and value == 1


def checked_origin(value: str) -> str:
    if type(value) is not str or len(value) > 512 or not value.isascii():
        raise _refuse()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _refuse() from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or value != f"https://{parsed.netloc}"
        or parsed.netloc != parsed.netloc.lower()
        or parsed.netloc.endswith(":")
        or port == 443
    ):
        raise _refuse()
    host = parsed.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) is None
            for part in host.split(".")
        ):
            raise _refuse() from None
    return value


def _private_path(value: Any) -> Path:
    if type(value) is not str or not value or len(value.encode()) > 4096 or "\0" in value:
        raise _refuse()
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise _refuse()
    return path


def _manifest(path: Path) -> dict[str, Any]:
    value = _object(history.read_private(path, 1024 * 1024))
    if value.keys() not in (
        {"version", "router_token_file", "keys"},
        {"version", "router_token_file", "keys", "ca_file"},
    ):
        raise _refuse()
    if (
        not known_version(value["version"])
        or type(value["keys"]) is not list
        or not 1 <= len(value["keys"]) <= 4096
    ):
        raise _refuse()
    value["router_token_file"] = _private_path(value["router_token_file"])
    if "ca_file" in value:
        value["ca_file"] = _private_path(value["ca_file"])
    keys: dict[tuple[str, str], Path] = {}
    for row in value["keys"]:
        if type(row) is not dict or row.keys() != {"cell", "deployment_id", "key_file"}:
            raise _refuse()
        if not is_cell_name(row["cell"]) or not is_identity(row["deployment_id"]):
            raise _refuse()
        identity = (row["cell"], row["deployment_id"])
        if identity in keys:
            raise _refuse()
        keys[identity] = _private_path(row["key_file"])
    value["keys"] = keys
    return value


def _router_token(manifest: dict[str, Any]) -> str:
    try:
        token = history.read_private(manifest["router_token_file"], 4096).decode("ascii").strip()
    except UnicodeError:
        raise _refuse() from None
    if re.fullmatch(r"lco_[0-9a-f]{128}", token) is None:
        raise _refuse()
    return token


def tls_context(manifest: dict[str, Any]) -> ssl.SSLContext:
    if "ca_file" not in manifest:
        return ssl.create_default_context()
    try:
        return ssl.create_default_context(
            cadata=history.read_private(manifest["ca_file"], 1024 * 1024).decode("ascii")
        )
    except (ValueError, UnicodeError, ssl.SSLError):
        raise _refuse() from None


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    limit: int,
    deadline: float,
    bearer: str = "",
    body: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    action: bool = False,
) -> tuple[int, dict[str, Any]]:
    remaining = min(_ACTION_WAIT_S if action else 15.0, deadline - time.monotonic())
    if remaining <= 0:
        raise _refuse()
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    # This serial client never carries one origin's cookies to another request.
    client.cookies.clear()
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    arguments: dict[str, Any] = {"headers": headers, "timeout": remaining}
    if body is not None:
        encoded = _encoded(body)
        if len(encoded) > _BODY_LIMIT:
            raise _refuse()
        arguments["content"] = encoded
        headers["Content-Type"] = "application/json"
    if form is not None:
        arguments["data"] = form
    async with asyncio.timeout(remaining):
        # A local deadline stops admission, not a remote handler already given work.
        async with client.stream(method, url, **arguments) as response:
            if response.status_code == 429:
                raise RateLimited("Cell administration rate limited")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise _refuse()
            length = response.headers.get("content-length")
            if length is not None and (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 12
                or int(length) > limit
            ):
                raise _refuse()
            raw = bytearray()
            async for chunk in response.aiter_raw(chunk_size=16384):
                if len(raw) + len(chunk) > limit:
                    raise _refuse()
                raw.extend(chunk)
            return response.status_code, _object(bytes(raw))


def _target(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        raise _refuse()
    # A newer router may add fields; the run stores and compares the ones it knows.
    target = {key: value[key] for key in history.TARGET_KEYS if key in value}
    history.check_target(target)
    checked_origin(target["origin"])
    return target


async def _census(
    client: httpx.AsyncClient, router: str, token: str, deadline: float
) -> list[dict[str, Any]]:
    status, answer = await request_json(
        client,
        "GET",
        router + "/cells/v1/operator/cells",
        bearer=token,
        limit=4 * 1024 * 1024,
        deadline=deadline,
    )
    if (
        status == 404
        and answer.get("code") == "ADMINISTRATION_UNPROVISIONED"
        and is_cell_name(answer.get("cell"))
    ):
        raise Unready(
            f"Cell {answer['cell']} has no administration identities; "
            "run `loom cell automation` for it, then run this again (with --resume once "
            "an outcome file exists)"
        )
    if (
        status == 409
        and answer.get("code") == "CELL_NOT_READY"
        and is_cell_name(answer.get("cell"))
    ):
        raise Unready(
            f"Cell {answer['cell']} is not serving and enforced: finish its attach (`loom "
            "cell attach`), or remove a cell that never attached (`loom cell remove` with "
            "that cell's settings), then run this again (with --resume once an outcome file "
            "exists)"
        )
    if (
        status != 200
        or not {"version", "cells"} <= answer.keys()
        or not known_version(answer["version"])
    ):
        raise _refuse()
    if type(answer["cells"]) is not list or not 1 <= len(answer["cells"]) <= 4096:
        raise _refuse()
    rows = [_target(row) for row in answer["cells"]]
    cells: set[str] = set()
    deployments: set[str] = set()
    origins: set[str] = set()
    for row in rows:
        if row["cell"] in cells or row["deployment_id"] in deployments or row["origin"] in origins:
            raise _refuse()
        cells.add(row["cell"])
        deployments.add(row["deployment_id"])
        origins.add(row["origin"])
    return sorted(rows, key=lambda row: row["cell"])


async def _point(
    client: httpx.AsyncClient, router: str, token: str, target: dict[str, Any], deadline: float
) -> None:
    endpoint = (
        router + "/cells/v1/operator/cells/" + quote(target["cell"], safe="") + "/administration"
    )
    status, answer = await request_json(
        client, "GET", endpoint, bearer=token, limit=256 * 1024, deadline=deadline
    )
    if (
        status != 200
        or not {"version", "cell"} <= answer.keys()
        or not known_version(answer["version"])
        or _target(answer["cell"]) != target
    ):
        raise _refuse()


def bot_signing_key(pem: bytes, thumbprint: str) -> tuple[Any, str]:
    """Load a bot's private key and its JWT algorithm; refuse a key whose public
    thumbprint is not `thumbprint`."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm

    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise _refuse() from None
    if isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1":
        algorithm, jwk = "ES256", ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    elif isinstance(key, ed25519.Ed25519PrivateKey):
        algorithm, jwk = "EdDSA", OKPAlgorithm.to_jwk(key.public_key(), as_dict=True)
    elif isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048:
        algorithm, jwk = "RS256", RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    else:
        raise _refuse()
    members = {name: jwk[name] for name in _THUMBPRINT_MEMBERS[jwk["kty"]]}
    actual_thumbprint = (
        base64.urlsafe_b64encode(hashlib.sha256(_encoded(members)).digest()).rstrip(b"=").decode()
    )
    if actual_thumbprint != thumbprint:
        raise _refuse()
    return key, algorithm


def bot_assertion(pem: bytes, *, name: str, thumbprint: str, endpoint: str) -> str:
    """Sign for one explicitly selected bot after checking its public key identity."""
    import jwt

    if (
        not is_identity(name)
        or not is_thumbprint(thumbprint)
        or type(endpoint) is not str
        or not endpoint.endswith("/oauth/token")
    ):
        raise _refuse()
    checked_origin(endpoint[: -len("/oauth/token")])
    key, algorithm = bot_signing_key(pem, thumbprint)
    now = int(time.time())
    claims = {
        "iss": name,
        "sub": name,
        "aud": endpoint,
        "iat": now,
        "exp": now + 120,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": thumbprint})


def bot_access(answer: dict[str, Any], name: str, issued: float) -> tuple[str, float]:
    """Bound the normal token response for an explicitly selected bot."""
    import jwt

    if not is_identity(name) or not {"access_token", "token_type", "expires_in"} <= answer.keys():
        raise _refuse()
    token, lifetime = answer["access_token"], answer["expires_in"]
    if (
        type(token) is not str
        or not 1 <= len(token) <= 16384
        or any(ord(char) < 33 or ord(char) > 126 for char in token)
        or answer["token_type"] != "Bearer"
        or type(lifetime) is not int
        or not DISPATCH_NEEDS_S <= lifetime <= TOKEN_LIFETIME_S
    ):
        raise _refuse()
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
    except jwt.PyJWTError:
        raise _refuse() from None
    # TLS and the server's normal verification supply authority, never this unverified view.
    # The token is judged by its own lifetime, not by this machine's wall clock, which
    # may differ from the cell's; the time left is counted on the monotonic clock.
    expires, starts = claims.get("exp"), claims.get("iat")
    if (
        type(expires) is not int
        or type(starts) is not int
        or not DISPATCH_NEEDS_S <= expires - starts <= TOKEN_LIFETIME_S
        or claims.get("sub") != "sa:" + name
    ):
        raise _refuse()
    end = issued + min(lifetime, expires - starts)
    if end - time.monotonic() < DISPATCH_NEEDS_S:
        raise _refuse()
    return token, end


async def _token(
    client: httpx.AsyncClient, target: dict[str, Any], key_file: Path, deadline: float
) -> tuple[str, float]:
    origin = target["origin"]
    status, metadata = await request_json(
        client,
        "GET",
        origin + "/.well-known/oauth-authorization-server",
        limit=16384,
        deadline=deadline,
    )
    endpoint = origin + "/oauth/token"
    if (
        status != 200
        or metadata.get("token_endpoint") != endpoint
        or metadata.get("issuer", origin) != origin
    ):
        raise _refuse()
    pem = history.read_private(key_file, 65536)
    automation = target["automation"]
    assertion = bot_assertion(
        pem, name=automation["name"], thumbprint=automation["thumbprint"], endpoint=endpoint
    )
    issued = time.monotonic()
    status, answer = await request_json(
        client,
        "POST",
        endpoint,
        limit=16384,
        deadline=deadline,
        form={
            "grant_type": "client_credentials",
            "client_id": target["automation"]["name"],
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
            "expires_in": str(TOKEN_LIFETIME_S),
        },
    )
    if status != 200:
        raise _refuse()
    return bot_access(answer, target["automation"]["name"], issued)


def _context(target: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
    value = {
        "version": 1,
        "expected_cell": target["cell"],
        "expected_deployment_id": target["deployment_id"],
        "expected_bot": target["automation"]["name"],
    }
    if state is not None:
        value.update(
            run_id=state["run_id"],
            attempt=state["outcomes"][target["cell"]]["attempt"],
            command_digest=state["command"]["digest"],
        )
    return value


def _same_context(actual: Any, expected: dict[str, Any]) -> bool:
    return type(actual) is dict and all(
        key in actual and type(actual[key]) is type(value) and actual[key] == value
        for key, value in expected.items()
    )


async def _capability(
    client: httpx.AsyncClient, target: dict[str, Any], token: str, action: str, deadline: float
) -> None:
    context = _context(target)
    status, answer = await request_json(
        client,
        "POST",
        target["origin"] + "/v1/admin/cell.capabilities",
        bearer=token,
        body={"context": context},
        limit=_CAPABILITIES_LIMIT,
        deadline=deadline,
    )
    if status != 200 or not {"version", "context", "actions", "limits"} <= answer.keys():
        raise _refuse()
    limits, actions = answer["limits"], answer["actions"]
    # A newer cell may list more actions and a wider max_body_bytes; a larger
    # action_timeout_s or max_response_bytes refuses.
    if (
        not known_version(answer["version"])
        or not _same_context(answer["context"], context)
        or type(limits) is not dict
        or not _ordered(limits.get("action_timeout_s"), _ACTION_TIMEOUT_S)
        or not _ordered(_BODY_LIMIT, limits.get("max_body_bytes"))
        or not _ordered(limits.get("max_response_bytes"), _ACTION_LIMIT)
        or type(actions) is not list
        or len(actions) > 1024
        or action not in actions
    ):
        raise _refuse()


def _ordered(low: Any, high: Any) -> bool:
    numbers = (int, float)
    return type(low) in numbers and type(high) in numbers and 0 < low <= high


def _completion(
    answer: dict[str, Any], target: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    required = {
        "version",
        "status",
        "context",
        "action",
        "started_audit",
        "completed_audit",
        "result",
    }
    if (
        not required <= answer.keys()
        or not known_version(answer["version"])
        or answer["status"] != "completed"
        or not _same_context(answer["context"], _context(target, state))
        or answer["action"] != state["command"]["action"]
    ):
        raise _refuse()
    for key in ("started_audit", "completed_audit"):
        if type(answer[key]) is not str or re.fullmatch(r"[0-9a-f]{64}", answer[key]) is None:
            raise _refuse()
    _result(answer["action"], answer["result"], state["command"]["arguments"])
    value = {key: answer[key] for key in ("version", "action", "started_audit", "completed_audit")}
    # A newer cell may echo more context fields; the state file keeps the ones sent.
    value["context"] = _context(target, state)
    value["result_digest"] = hashlib.sha256(_encoded(answer["result"])).hexdigest()
    if len(_encoded(value)) > 2048:
        raise _refuse()
    return value


def _result(action: str, value: Any, arguments: dict[str, Any]) -> None:
    """A completed mutation is its status and audit hashes; a read must also print."""
    # request_json capped the answer's bytes at _ACTION_LIMIT, as the cell measured it.
    if type(value) is not dict:
        raise _refuse()
    if action not in _READ_ROWS:
        return
    field, keys = _READ_ROWS[action]
    rows = value.get(field)
    if (
        type(rows) is not list
        or len(rows) > arguments.get("limit", len(rows))
        or any(type(row) is not dict or not keys <= row.keys() for row in rows)
    ):
        raise _refuse()


def _no_action(answer: dict[str, Any], target: dict[str, Any], state: dict[str, Any]) -> str | None:
    required = {"version", "status", "phase", "context", "action", "code"}
    if (
        required <= answer.keys()
        and known_version(answer["version"])
        and answer["status"] == "refused"
        and _same_context(answer["context"], _context(target, state))
        and answer["action"] == state["command"]["action"]
        and answer["phase"] == "before_business"
        and type(answer["code"]) is str
        and answer["code"] in _REFUSAL_CODES
    ):
        return answer["code"].upper()
    return None


def _adopt(
    state: dict[str, Any] | None,
    command: Command | None,
    targets: list[dict[str, Any]],
    router: str,
    path: Path,
) -> dict[str, Any]:
    if state is None:
        if command is None:
            raise _refuse()
        state = history.new_state(command, router=router, targets=targets, run_id=str(uuid.uuid4()))
        history.write_state(path, state, exclusive=True)
        return state
    if history.has_uncertainty(state) or state["router"] != router or command is not None:
        raise _refuse()
    current = {target["cell"]: target for target in targets}
    if any(current.get(target["cell"]) != target for target in state["targets"]):
        raise _refuse()
    old = {target["cell"] for target in state["targets"]}
    state["targets"] = targets
    for target in targets:
        if target["cell"] not in old:
            state["outcomes"][target["cell"]] = {
                "status": "pending",
                "attempt": 0,
                "code": "",
                "completion": None,
            }
    history.write_state(path, state)
    return state


def _mark(
    state: dict[str, Any],
    target: dict[str, Any],
    status: str,
    *,
    code: str = "",
    completion: dict[str, Any] | None = None,
) -> None:
    outcome = state["outcomes"][target["cell"]]
    if outcome["status"] in {"pending", "known-no-action"}:
        outcome["attempt"] += 1
    outcome.update(status=status, code=code, completion=completion)


def _deadline_reached() -> None:
    # The cell it stops before was not marked dispatching, so it stays pending for --resume.
    print("The run reached its one-hour deadline; continue it with --resume", file=sys.stderr)


async def _cell(
    client: httpx.AsyncClient,
    target: dict[str, Any],
    state: dict[str, Any],
    manifest: dict[str, Any],
    router: str,
    router_token: str,
    path: Path,
    deadline: float,
) -> bool:
    try:
        await _point(client, router, router_token, target, deadline)
        token, token_end = await _token(
            client, target, manifest["keys"][(target["cell"], target["deployment_id"])], deadline
        )
        await _capability(client, target, token, state["command"]["action"], deadline)
        if deadline - time.monotonic() < DISPATCH_NEEDS_S:
            _deadline_reached()
            return False
        if token_end - time.monotonic() < DISPATCH_NEEDS_S:
            raise _refuse()
        preview = _context(target, state)
        preview["attempt"] += 1
        # Reached only by a context larger than CONTEXT_BYTES, which a test pins; it then
        # records PREFLIGHT_REFUSED, not an unsettled outcome for a body request_json would
        # refuse to send.
        if len(_encoded({"context": preview, **state["command"]["arguments"]})) > _BODY_LIMIT:
            raise _refuse()
    except Exception as e:  # noqa: BLE001 — preflight has invoked no administration business helper
        # A request the run's deadline cut short leaves the cell pending, as above.
        if deadline - time.monotonic() < DISPATCH_NEEDS_S:
            _deadline_reached()
            return False
        refusal = history.RATE_LIMITED if isinstance(e, RateLimited) else history.PREFLIGHT_REFUSED
        _mark(state, target, "known-no-action", code=refusal)
        history.write_state(path, state)
        print(target["cell"] + " known-no-action " + refusal, file=sys.stderr)
        return False
    _mark(state, target, "dispatching")
    history.write_state(path, state)
    body = {"context": _context(target, state), **state["command"]["arguments"]}
    try:
        status, answer = await request_json(
            client,
            "POST",
            target["origin"] + "/v1/admin/cell." + state["command"]["action"],
            bearer=token,
            body=body,
            limit=_ACTION_LIMIT,
            deadline=min(deadline, time.monotonic() + _ACTION_WAIT_S),
            action=True,
        )
        code = _no_action(answer, target, state)
        if code is None and status != 200:
            raise _refuse()
        completion = _completion(answer, target, state) if code is None else None
    except Exception:  # noqa: BLE001 — every post-send failure must retain uncertain completion
        outcome_status = "UNSETTLED" if state["command"]["mutating"] else "known-no-action"
        code = (
            history.COMPLETION_UNKNOWN if state["command"]["mutating"] else history.READ_INCOMPLETE
        )
        _mark(state, target, outcome_status, code=code)
        history.write_state(path, state)
        print(target["cell"] + " " + outcome_status + " " + code, file=sys.stderr)
        return False
    if code is not None:
        _mark(state, target, "known-no-action", code=code)
        history.write_state(path, state)
        print(target["cell"] + " known-no-action " + code, file=sys.stderr)
        return False
    _mark(state, target, "completed", completion=completion)
    history.write_state(path, state)
    print(target["cell"] + " completed")
    if not state["command"]["mutating"]:
        print(json.dumps(answer["result"], sort_keys=True, ensure_ascii=True, allow_nan=False))
    return True


async def _execute(
    router: str,
    credentials: Path,
    state_path: Path,
    command: Command | None,
    state: dict[str, Any] | None,
) -> int:
    import httpx

    deadline = time.monotonic() + 3600
    router = checked_origin(router)
    manifest = _manifest(credentials)
    token = _router_token(manifest)
    transport = httpx.AsyncHTTPTransport(verify=tls_context(manifest), retries=0, trust_env=False)
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False, timeout=15.0
    ) as client:
        targets = await _census(client, router, token, deadline)
        if any((row["cell"], row["deployment_id"]) not in manifest["keys"] for row in targets):
            raise _refuse()
        state = _adopt(state, command, targets, router, state_path)
        for target in targets:
            if state["outcomes"][target["cell"]]["status"] == "completed":
                continue
            # A cell given less than an action's wait stays pending for --resume.
            if deadline - time.monotonic() < DISPATCH_NEEDS_S:
                _deadline_reached()
                return 1
            if not await _cell(
                client, target, state, manifest, router, token, state_path, deadline
            ):
                return 1
        final = await _census(client, router, token, deadline)
        if final != targets or any(
            row["status"] != "completed" for row in state["outcomes"].values()
        ):
            raise _refuse()
    return 0


def execute(
    *,
    router: str,
    credentials: Path,
    state_path: Path,
    command: Command | None,
    state: dict[str, Any] | None,
) -> int:
    """Run once under the caller's lock, without replaying a sent action.

    DNS, regular-file I/O and cancellation retain the normal runtime's scheduling
    limits. A local timeout supplies no remote write or process-quiescence proof.
    """
    try:
        return asyncio.run(_execute(router, credentials, state_path, command, state))
    except Unready as e:
        print(e, file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 — custody and transport failures must never print private details
        print("Cell administration stopped without complete confirmation", file=sys.stderr)
        return 1
