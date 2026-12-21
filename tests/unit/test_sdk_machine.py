"""The SDK's bot login: where a CI job's OIDC token comes from, what it sends
to /oauth/token, and when it asks for a new hour-long token."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk" / "python"))

from loom import machine
from loom.errors import AuthInvalid, LoomError

from tests.unit.sdk_signin_header import FAILED_LINE, Handler, Op, assert_refusal, blocking_get


@pytest.fixture
def token_endpoint(monkeypatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    def post(url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        assert url == "https://loom.example/oauth/token"
        sent.append(data)
        body = {"access_token": f"t{len(sent)}", "token_type": "Bearer", "expires_in": 3600}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(machine.httpx, "post", post)
    for var in ("LOOM_WORKLOAD_TOKEN", "LOOM_WORKLOAD_TOKEN_FILE", "ACTIONS_ID_TOKEN_REQUEST_URL"):
        monkeypatch.delenv(var, raising=False)
    return sent


def test_a_ci_token_from_a_file_is_exchanged(token_endpoint, tmp_path, monkeypatch) -> None:
    (tmp_path / "oidc").write_text("ci-token\n")
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN_FILE", str(tmp_path / "oidc"))
    assert machine.MachineLogin("https://loom.example", "deploy").token() == "t1"
    [form] = token_endpoint
    assert form["grant_type"] == machine.TOKEN_EXCHANGE and form["subject_token"] == "ci-token"
    assert form["client_id"] == "deploy"


def test_a_ci_job_is_asked_for_its_token_with_the_audience(token_endpoint, monkeypatch) -> None:
    asked: dict[str, Any] = {}

    def get(url: str, *, headers: dict[str, str], timeout: float) -> Any:
        asked.update(url=url, auth=headers["Authorization"])
        return httpx.Response(200, json={"value": "ci-token"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(machine.httpx, "get", get)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://ci.example/token?api-version=2.0")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "job-bearer")
    machine.MachineLogin("https://loom.example", "deploy", audience="loom").token()
    # The runner's own query stays, the audience joins it.
    assert httpx.URL(asked["url"]).params == httpx.QueryParams("api-version=2.0&audience=loom")
    assert asked["auth"] == "Bearer job-bearer"
    assert token_endpoint[0]["subject_token"] == "ci-token"


def test_no_key_and_no_ci_token_says_what_is_missing(token_endpoint) -> None:
    with pytest.raises(AuthInvalid, match="LOOM_CLIENT_KEY_FILE"):
        machine.MachineLogin("https://loom.example", "deploy").token()


def test_the_token_is_kept_until_shortly_before_it_runs_out(
    token_endpoint, tmp_path, monkeypatch
) -> None:
    (tmp_path / "oidc").write_text("ci-token")
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN_FILE", str(tmp_path / "oidc"))
    login = machine.MachineLogin("https://loom.example", "deploy")
    assert login.token() == login.token() == "t1"
    login._renew_at = login._expires_at = 0  # an hour later
    assert login.token() == "t2"
    assert login.token(refused="t2") == "t3"  # the server said 401 to it


def test_a_bots_token_goes_only_to_its_server(token_endpoint, tmp_path, monkeypatch) -> None:
    (tmp_path / "oidc").write_text("ci-token")
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN_FILE", str(tmp_path / "oidc"))
    login = machine.MachineLogin("https://loom.example", "deploy")
    with pytest.raises(AuthInvalid):
        next(login.sync_auth_flow(httpx.Request("GET", "https://elsewhere.example/v1/x")))


def test_a_ci_token_given_in_the_environment_is_exchanged(token_endpoint, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "env-token")
    machine.MachineLogin("https://loom.example", "deploy").token()
    assert token_endpoint[0]["subject_token"] == "env-token"


def test_a_renewal_that_fails_keeps_the_token_until_it_runs_out(monkeypatch, tmp_path) -> None:
    # The platform handed the job one CI token: spent on the first exchange.
    spent = {"error": "invalid_grant", "error_description": "used already"}
    answers = [
        httpx.Response(200, json={"access_token": "t1", "expires_in": 3600}),
        httpx.Response(400, json=spent),
        httpx.Response(400, json=spent),
    ]
    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: answers.pop(0))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "once")
    login = machine.MachineLogin("https://loom.example", "deploy")
    assert login.token() == "t1"
    login._renew_at, login._expires_at = 0, machine.time.time() + 60  # inside the renewal window
    assert login.token() == "t1"
    login._renew_at = login._expires_at = 0
    with pytest.raises(AuthInvalid):
        login.token()


def test_a_key_signs_for_the_endpoint_the_server_names(monkeypatch, tmp_path) -> None:
    import jwt as pyjwt

    from server.auth import machines

    private, _ = machines.generate_key()
    (tmp_path / "bot.pem").write_bytes(private)
    sent: list[dict[str, str]] = []

    def get(url: str, timeout: float) -> httpx.Response:
        assert url == "http://loom.svc:7777/.well-known/oauth-authorization-server"
        meta = {"token_endpoint": "https://loom.example.com/oauth/token"}
        return httpx.Response(200, json=meta, request=httpx.Request("GET", url))

    def post(url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        assert url == "http://loom.svc:7777/oauth/token"  # sent where the bot reaches it
        sent.append(data)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})

    monkeypatch.setattr(machine.httpx, "get", get)
    monkeypatch.setattr(machine.httpx, "post", post)
    login = machine.MachineLogin(
        "http://loom.svc:7777", "triage", key_file=str(tmp_path / "bot.pem")
    )
    login.token()
    claims = pyjwt.decode(sent[0]["client_assertion"], options={"verify_signature": False})
    assert claims["aud"] == "https://loom.example.com/oauth/token"


def test_a_key_on_an_org_host_signs_for_the_host_it_hands_sign_in_to(monkeypatch, tmp_path) -> None:
    import jwt as pyjwt

    from server.auth import machines

    private, _ = machines.generate_key()
    (tmp_path / "bot.pem").write_bytes(private)
    sent: list[dict[str, str]] = []

    def get(url: str, timeout: float) -> httpx.Response:
        handed = {"error": "sign_in_elsewhere", "authorization_server": "https://loom.example.com"}
        return httpx.Response(404, json=handed, request=httpx.Request("GET", url))

    def post(url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        assert url == "https://acme.orgs.example.com/oauth/token"  # the grant stays here
        sent.append(data)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})

    monkeypatch.setattr(machine.httpx, "get", get)
    monkeypatch.setattr(machine.httpx, "post", post)
    login = machine.MachineLogin(
        "https://acme.orgs.example.com", "triage", key_file=str(tmp_path / "bot.pem")
    )
    assert login.token() == "t"
    claims = pyjwt.decode(sent[0]["client_assertion"], options={"verify_signature": False})
    assert claims["aud"] == "https://loom.example.com/oauth/token"


def test_a_short_token_is_renewed_halfway(monkeypatch) -> None:
    answers = [
        httpx.Response(200, json={"access_token": f"t{i}", "expires_in": 240}) for i in (1, 2)
    ]
    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: answers.pop(0))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    login = machine.MachineLogin("https://loom.example", "deploy")
    assert login.token() == "t1"
    assert login._expires_at - login._renew_at == pytest.approx(120, abs=2)


def test_the_cli_reads_a_bots_claims_before_its_first_request(token_endpoint, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    login = machine.MachineLogin("https://loom.example", "deploy")
    assert login.current_token() == "t1" and len(token_endpoint) == 1


def test_a_renewal_lost_to_the_network_keeps_the_token_and_waits(monkeypatch) -> None:
    calls: list[int] = []

    def post(*a: Any, **k: Any) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json={"access_token": "t1", "expires_in": 3600})
        raise httpx.ConnectError("Loom unreachable")

    monkeypatch.setattr(machine.httpx, "post", post)
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    login = machine.MachineLogin("https://loom.example", "deploy")
    login.token()
    login._renew_at = 0  # due for renewal, with the token still good
    assert [login.token() for _ in range(5)] == ["t1"] * 5
    assert len(calls) == 2  # one failed renewal, then it waits


def test_a_page_that_is_not_loom_keeps_the_token_in_hand(monkeypatch) -> None:
    answers = [
        httpx.Response(200, json={"access_token": "t1", "expires_in": 3600}),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(502, text="{not json", headers={"content-type": "application/json"}),
    ]
    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: answers.pop(0))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    login = machine.MachineLogin("https://loom.example", "deploy")
    login.token()
    for _ in range(2):
        login._renew_at = 0
        assert login.token() == "t1"


@pytest.mark.parametrize(("status", "category"), [(503, "dependency"), (429, "capacity")])
def test_a_busy_server_is_retryable_not_a_refusal(monkeypatch, status: int, category: str) -> None:
    from loom.errors import BackendUnavailable

    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: httpx.Response(status, json={}))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    with pytest.raises(BackendUnavailable) as info:
        machine.MachineLogin("https://loom.example", "deploy").token()
    assert (info.value.category, info.value.retryable) == (category, True)


_FAILED = [
    ("busy", "BackendUnavailable"),
    ("refused", "AuthInvalid"),
    ("not json", "AuthInvalid"),
    ("no key", "AuthInvalid"),
    ("unreachable", "BackendUnavailable"),
]


def _answer(url: str, which: str) -> httpx.Response:
    request = httpx.Request("GET", url)
    if which == "unreachable":
        raise httpx.ConnectError("refused", request=request)
    return {
        "busy": httpx.Response(503, request=request),
        "refused": httpx.Response(403, request=request),
        "not json": httpx.Response(200, text="<html>sign in</html>", request=request),
        "no key": httpx.Response(200, json={"other": 1}, request=request),
    }[which]


@pytest.mark.parametrize(("which", "error"), _FAILED)
def test_a_failed_discovery_is_a_loom_error(monkeypatch, which: str, error: str) -> None:
    monkeypatch.setattr(machine.httpx, "get", lambda url, timeout: _answer(url, which))
    login = machine.MachineLogin(
        "https://loom.example", "deploy", key_source=("LOOM_CLIENT_KEY", "k")
    )
    with pytest.raises(getattr(machine, error)):
        login.token()


@pytest.mark.parametrize(("which", "error"), _FAILED)
def test_a_failed_ci_proof_fetch_is_a_loom_error(
    token_endpoint, monkeypatch, which: str, error: str
) -> None:
    def get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        return _answer(url, which)

    monkeypatch.setattr(machine.httpx, "get", get)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://ci.example/token")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "job-bearer")
    with pytest.raises(getattr(machine, error)):
        machine.MachineLogin("https://loom.example", "deploy", audience="loom").token()
    assert token_endpoint == []


def test_a_malformed_answer_keeps_the_token_in_hand(monkeypatch) -> None:
    answers = [
        httpx.Response(200, json={"access_token": "t1", "expires_in": 3600}),
        httpx.Response(200, json={"access_token": "t2", "expires_in": None}),
    ]
    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: answers.pop(0))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    login = machine.MachineLogin("https://loom.example", "deploy")
    login.token()
    login._renew_at = 0
    assert login.token() == "t1"


@pytest.mark.parametrize(
    "body",
    [
        {"access_token": "a", "expires_in": "soon"},
        {"access_token": "a", "expires_in": None},
        {"access_token": "a", "expires_in": True},
        {"access_token": None},
        {"access_token": ""},
        {"expires_in": 3600},
    ],
)
def test_a_token_answer_of_the_wrong_shape_is_refused(monkeypatch, body: dict[str, Any]) -> None:
    monkeypatch.setattr(machine.httpx, "post", lambda *a, **k: httpx.Response(200, json=body))
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci")
    with pytest.raises(AuthInvalid, match="bot 'deploy': "):
        machine.MachineLogin("https://loom.example", "deploy").token()


@pytest.fixture
def signed(monkeypatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    def get(url: str, timeout: float) -> httpx.Response:
        meta = {"token_endpoint": "https://loom.example/oauth/token"}
        return httpx.Response(200, json=meta, request=httpx.Request("GET", url))

    def post(url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        sent.append(data)
        return httpx.Response(200, json={"access_token": f"t{len(sent)}", "expires_in": 3600})

    monkeypatch.setattr(machine.httpx, "get", get)
    monkeypatch.setattr(machine.httpx, "post", post)
    for var in machine._KEY_SOURCES:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_CLIENT_ID", "triage")
    return sent


_NO_USERINFO = "MachineLogin: server must be an http(s) URL without user:password@"
_NO_HOST = "MachineLogin: server must be an http(s) URL with a host"


@pytest.mark.parametrize(
    ("server", "said"),
    [
        ("https://ci:made-up@loom.example", _NO_USERINFO),
        ("https://loom.example/a@b", f"{_NO_USERINFO}; an @ in its path is written %40"),
        ("https://ci%40loom.example", f"{_NO_USERINFO}; an @ in its path is written %40"),
        ("loom.example", _NO_HOST),
        ("ci:made-up@loom.example", _NO_HOST),
    ],
    ids=["user information", "an @ in the path", "%40 in the host part", "no scheme", "no host"],
)
def test_a_bot_login_is_not_built_for_an_address_the_client_does_not_send_to(
    signed, monkeypatch, server: str, said: str
) -> None:
    """Fails when a bot login is built on a server address the transport refuses, where
    its token request and its metadata read would go; when the refusal is another text,
    class or retryable flag than the transport's under the login's own subject; or when
    a login is no longer built on an address whose path writes an `@` as `%40`."""

    def sent(*args: Any, **kwargs: Any) -> httpx.Response:
        raise AssertionError("a request was built for an address the client does not send to")

    monkeypatch.setattr(machine.httpx, "post", sent)
    monkeypatch.setattr(machine.httpx, "get", sent)
    monkeypatch.setenv("LOOM_CLIENT_KEY", "example-key")
    for build in (
        lambda: machine.MachineLogin(server, "triage"),
        lambda: machine.machine_login(server),
    ):
        with pytest.raises(LoomError) as refused:
            build()
        assert type(refused.value) is LoomError and str(refused.value) == said
        assert (refused.value.category, refused.value.retryable) == ("input", False)
    taken = machine.MachineLogin("https://loom.example/a%40b/", "triage")
    assert taken.server == "https://loom.example/a%40b"


@pytest.mark.parametrize("named_by", ["base_url", "LOOM_BASE_URL"])
def test_an_agent_on_an_address_the_transport_refuses_looks_up_no_credential(
    signed, monkeypatch, named_by: str
) -> None:
    """Fails when an agent whose server address the transport refuses builds the bot
    login `LOOM_CLIENT_ID` describes, looks up a stored session or reads the token file
    before it raises the transport's refusal."""
    import loom.transport as tmod
    from loom import Agent

    def looked_up(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a credential was looked up for an address no request goes to")

    for name in ("machine_login", "stored_login", "token_from_file"):
        monkeypatch.setattr(tmod, name, looked_up)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    monkeypatch.setenv("LOOM_CLIENT_KEY", "example-key")
    address = "https://ci:made-up@loom.example"
    monkeypatch.setenv("LOOM_BASE_URL", address if named_by == "LOOM_BASE_URL" else "")
    given = {"base_url": address} if named_by == "base_url" else {}
    with pytest.raises(LoomError) as refused:
        Agent("acme", "team", "a", **given)
    assert str(refused.value) == "Transport: base_url must be an http(s) URL without user:password@"
    assert (refused.value.category, refused.value.retryable) == ("input", False)
    assert signed == []


def _verified(form: dict[str, str], public: bytes) -> dict[str, Any]:
    import jwt as pyjwt

    aud = "https://loom.example/oauth/token"
    return dict(pyjwt.decode(form["client_assertion"], public, algorithms=["ES256"], audience=aud))


def test_a_key_given_in_the_environment_signs(signed, monkeypatch) -> None:
    # As a secret manager injects it (an ECS or Kubernetes secret as an env var).
    from server.auth import machines

    private, public = machines.generate_key()
    monkeypatch.setenv("LOOM_CLIENT_KEY", private.decode())
    machine.machine_login("https://loom.example").token()  # type: ignore[union-attr]
    assert _verified(signed[0], public)["sub"] == "triage"


def test_a_key_in_aws_secrets_manager_is_read_for_each_token(signed, monkeypatch) -> None:
    import types

    from server.auth import machines

    keys = [machines.generate_key(), machines.generate_key()]
    asked: list[tuple[str | None, str]] = []

    class _Client:
        def __init__(self, region: str | None) -> None:
            self.region = region

        def get_secret_value(self, SecretId: str) -> dict[str, str]:
            asked.append((self.region, SecretId))
            return {"SecretString": keys[len(asked) - 1][0].decode()}  # rotated in between

    fake = types.SimpleNamespace(client=lambda name, region_name=None: _Client(region_name))
    monkeypatch.setitem(sys.modules, "boto3", fake)
    arn = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:loom/triage"
    monkeypatch.setenv("LOOM_CLIENT_KEY_SECRET", arn)
    login = machine.machine_login("https://loom.example")
    assert login is not None
    login.token()
    login.token(refused="t1")  # the next token signs with the rotated key
    assert asked == [("eu-west-1", arn)] * 2
    assert _verified(signed[0], keys[0][1]) and _verified(signed[1], keys[1][1])


def test_secrets_manager_away_keeps_the_token_in_hand(signed, monkeypatch) -> None:
    import types

    from server.auth import machines

    calls = {"n": 0}

    class _Client:
        def get_secret_value(self, SecretId: str) -> dict[str, str]:
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("throttled")
            return {"SecretString": machines.generate_key()[0].decode()}

    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: _Client())
    )
    monkeypatch.setenv("LOOM_CLIENT_KEY_SECRET", "loom/triage")
    login = machine.machine_login("https://loom.example")
    assert login is not None and login.token() == "t1"
    login._renew_at = 0  # due for renewal, and the secret cannot be read now
    assert login.token() == "t1"


def test_two_key_sources_at_once_are_refused(signed, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LOOM_CLIENT_KEY_FILE", str(tmp_path / "bot.pem"))
    monkeypatch.setenv("LOOM_CLIENT_KEY", "example-key")
    with pytest.raises(AuthInvalid, match="not several"):
        machine.machine_login("https://loom.example")


def test_a_key_that_is_not_a_pem_names_its_source(signed, monkeypatch) -> None:
    # As `docker --env-file` leaves it: the newlines written as "\n".
    from server.auth import machines

    private, _ = machines.generate_key()
    monkeypatch.setenv("LOOM_CLIENT_KEY", private.decode().replace("\n", "\\n"))
    with pytest.raises(AuthInvalid, match="LOOM_CLIENT_KEY: not a PEM private key"):
        machine.machine_login("https://loom.example").token()  # type: ignore[union-attr]


def test_a_secret_stored_as_binary_is_a_configuration_error(signed, monkeypatch) -> None:
    import types

    class _Client:
        def get_secret_value(self, SecretId: str) -> dict[str, bytes]:
            return {"SecretBinary": b"\x01"}

    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: _Client())
    )
    monkeypatch.setenv("LOOM_CLIENT_KEY_SECRET", "loom/triage")
    with pytest.raises(AuthInvalid, match="stored as text"):
        machine.machine_login("https://loom.example").token()  # type: ignore[union-attr]


# ---- a bot's token and the runner's request token on the Authorization header ----


def _loud(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The SDK's records at WARNING and above."""
    return [r for r in caplog.records if r.name == "loom" and r.levelno >= logging.WARNING]


async def _send(how: str, auth: httpx.Auth, op: Handler) -> None:
    """One request authorized by `auth` to a server that answers with `op`: an operation
    call of a `Transport`, or httpx's blocking client."""
    import loom.transport as tmod

    if how == "blocking":
        return await asyncio.to_thread(blocking_get, "https://loom.example", auth, op)
    t = tmod.Transport("https://loom.example", auth=auth)
    # The transport alone: a new client would drop `auth`.
    t._client._transport = httpx.MockTransport(op)
    try:
        await t.post("/v1/memory.set", {"key": "k", "value": "v"})
    finally:
        await t.close()


def _issues(monkeypatch: pytest.MonkeyPatch, *tokens: str) -> None:
    """A token endpoint that issues `tokens` in turn to a bot with a CI token."""
    left = list(tokens)

    def post(url: str, *, data: dict[str, str], timeout: float) -> httpx.Response:
        return httpx.Response(200, json={"access_token": left.pop(0), "expires_in": 3600})

    monkeypatch.setattr(machine.httpx, "post", post)
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "made-up-proof")


@pytest.mark.parametrize("how", ["post", "blocking"])
async def test_a_bot_s_token_that_is_not_printable_ascii_is_refused_before_any_request(
    monkeypatch, caplog, how: str
) -> None:
    """Fails when a request is built on a bot's token that holds a character outside
    printable ASCII, when the refusal is another class, is retried or carries a cause,
    or when the error, its traceback or a log record holds a part of the token."""
    _issues(monkeypatch, "sk-made\nup-key")
    op = Op()
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await _send(how, machine.MachineLogin("https://loom.example", "deploy"), op)
    assert_refusal(refused.value, "the token from bot:deploy", caplog)
    assert op.bearers == []
    assert [r.levelname for r in _loud(caplog)] == (["ERROR"] if how == "post" else [])
    assert all(re.fullmatch(FAILED_LINE, r.getMessage()) for r in _loud(caplog))


@pytest.mark.parametrize("how", ["post", "blocking"])
async def test_a_bot_s_fresh_token_that_is_not_printable_ascii_is_refused_after_the_401(
    monkeypatch, caplog, how: str
) -> None:
    """Fails when the request resent after a 401 is built on a second issued token that
    holds a character outside printable ASCII: only the first request reaches the server."""
    _issues(monkeypatch, "t1", "sk-made\nup-key")
    op = Op(401)
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await _send(how, machine.MachineLogin("https://loom.example", "deploy"), op)
    assert_refusal(refused.value, "the token from bot:deploy", caplog)
    assert op.bearers == ["Bearer t1"]


async def test_a_bot_s_blocking_request_is_resent_once_with_a_fresh_token_after_a_401(
    monkeypatch,
) -> None:
    """Fails when a bot's token is not sent as issued, or a 401 is not followed by one
    resend that carries the next issued token."""
    _issues(monkeypatch, "t1", "t2")
    op = Op(401)
    await _send("blocking", machine.MachineLogin("https://loom.example", "deploy"), op)
    assert op.bearers == ["Bearer t1", "Bearer t2"]


@pytest.mark.parametrize("how", ["post", "blocking"])
async def test_a_bot_s_token_is_sent_with_its_ends_stripped_and_still_replaced_after_a_401(
    monkeypatch, how: str
) -> None:
    """Fails when a bot's token goes on the header with the whitespace at its ends, or
    when the 401 that follows no longer leads to a new token: the bot is asked again
    with the token as issued."""
    _issues(monkeypatch, "t1\n", "t2")
    op = Op(401)
    await _send(how, machine.MachineLogin("https://loom.example", "deploy"), op)
    assert op.bearers == ["Bearer t1", "Bearer t2"]


class _Runner:
    """The CI runner's token request: keeps the `Authorization` header of every ask."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, request_token: str) -> None:
        self.bearers: list[str] = []
        monkeypatch.setattr(machine.httpx, "get", self)
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://ci.example/token")
        monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", request_token)

    def __call__(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        self.bearers.append(headers["Authorization"])
        return httpx.Response(200, json={"value": "ci-token"}, request=httpx.Request("GET", url))


@pytest.mark.parametrize("inside", ["\n", "\t", "\u00e9"], ids=["a line feed", "a tab", "U+00E9"])
async def test_a_runner_s_request_token_that_is_not_printable_ascii_is_refused_before_it_is_asked(
    token_endpoint, monkeypatch, caplog, inside: str
) -> None:
    """Fails when the runner is asked with a request token that holds a character outside
    printable ASCII, when the call is made again, or when the refusal, its traceback or
    a log record holds a part of the value."""
    import loom.transport as tmod

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(tmod.asyncio, "sleep", no_sleep)
    runner = _Runner(monkeypatch, f"sk-made{inside}up-key")
    login = machine.MachineLogin("https://loom.example", "deploy", audience="loom")
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        login.token()
    assert_refusal(refused.value, "ACTIONS_ID_TOKEN_REQUEST_TOKEN", caplog)
    assert _loud(caplog) == []
    op = Op()
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await _send("post", login, op)
    assert_refusal(refused.value, "ACTIONS_ID_TOKEN_REQUEST_TOKEN", caplog)
    assert runner.bearers == [] and token_endpoint == [] and op.bearers == []
    assert [r.levelname for r in _loud(caplog)] == ["ERROR"]
    assert re.fullmatch(FAILED_LINE, _loud(caplog)[0].getMessage())


def test_a_runner_s_request_token_is_sent_with_its_ends_stripped(
    token_endpoint, monkeypatch
) -> None:
    """Fails when the runner's request token goes on the header with the whitespace at
    its ends."""
    runner = _Runner(monkeypatch, "job-bearer\n")
    machine.MachineLogin("https://loom.example", "deploy", audience="loom").token()
    assert runner.bearers == ["Bearer job-bearer"]


def test_a_blank_runner_s_request_token_counts_as_not_set(token_endpoint, monkeypatch) -> None:
    """Fails when a request token of whitespace only is sent to the runner instead of
    being refused as a missing source."""
    runner = _Runner(monkeypatch, "  \t ")
    with pytest.raises(AuthInvalid, match="LOOM_CLIENT_KEY_FILE.*LOOM_WORKLOAD_AUDIENCE"):
        machine.MachineLogin("https://loom.example", "deploy", audience="loom").token()
    assert runner.bearers == [] and token_endpoint == []


def test_a_bot_keeps_its_token_when_a_renewal_refuses_the_runner_s_request_token(
    token_endpoint, monkeypatch
) -> None:
    """Fails when a renewal that refuses the runner's request token drops a bot's token
    that has not run out, or asks the runner with that request token."""
    runner = _Runner(monkeypatch, "job-bearer")
    login = machine.MachineLogin("https://loom.example", "deploy", audience="loom")
    assert login.token() == "t1"
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "sk-made\nup-key")
    login._renew_at = 0  # due for renewal, and not yet run out
    assert login.token() == "t1"
    assert runner.bearers == ["Bearer job-bearer"] and len(token_endpoint) == 1
