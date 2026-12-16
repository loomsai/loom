"""The feed mints its installation token from an application key file at each run.

A scripted transport stands in for the code host and a recording client for the
record, over the real request and statement builders. The key is generated here.
"""

import argparse
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from server.cli import tracker_feed as cli
from server.clients import github_feed as client
from server.tracker.app import github_feed as app
from server.tracker.domain.github_feed import FeedInputError
from tests.unit.ch_fake import RecordingCH

OWNER = "00000000-0000-0000-0000-000000000001"
TARGET = "00000000-0000-0000-0000-000000000002"
NOW = datetime(2025, 1, 2, tzinfo=UTC)
NOW_MS = int(NOW.timestamp()) * 1000
CURSOR = NOW - timedelta(days=1)
SINCE = "2024-12-31T23:59:59Z"  # the cursor, one second earlier: `since` is exclusive
LATER = (NOW + timedelta(hours=1)).isoformat()
SEALED = "sealed-read-only-token"
LISTS = {"issues": "items", "issues/comments": "comments", "pulls/comments": "review_comments"}
READ_ONLY = {"metadata": "read", "issues": "read", "pull_requests": "read"}


def _pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    text = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return text, key.public_key()


@pytest.fixture(scope="module")
def keys():
    """Two application keys: a run that keeps the first one fails the second's check."""
    return _pem(), _pem()


def _bearer(request):
    return request.headers["authorization"].removeprefix("Bearer ")


class Host:
    """A scripted code host: it checks each assertion against the application's public
    key, mints numbered tokens, serves the streams' pages and records every request."""

    def __init__(self, public_key):
        self.public_key = public_key
        self.permissions = dict(READ_ONLY)
        self.valid = SEALED
        self.minted = []
        self.assertions = []
        self.requests = []
        self.pages = {stream: [] for stream in LISTS.values()}
        self.revoke_at = []  # predicates, taken in order: the matching request is refused

    def _mint(self, request):
        assert request.url.path == "/app/installations/42/access_tokens"
        assert json.loads(request.content) == {"repositories": ["repo"]}
        assertion = _bearer(request)
        claims = jwt.decode(assertion, self.public_key, algorithms=["RS256"], issuer="app-7")
        assert claims["exp"] - claims["iat"] <= 600
        self.assertions.append(assertion)
        self.valid = f"minted-token-{len(self.minted) + 1}"
        self.minted.append(self.valid)
        return httpx.Response(201, json={"token": self.valid, "permissions": self.permissions})

    def __call__(self, request):
        self.requests.append(request)
        if request.method == "POST":
            return self._mint(request)
        if self.revoke_at and self.revoke_at[0](request):
            self.revoke_at.pop(0)
            self.valid = None
        if _bearer(request) != self.valid:
            return httpx.Response(401, json={"message": "Bad credentials"})
        path = request.url.path.removeprefix("/repos/widgets/repo").removeprefix("/")
        if not path:
            return httpx.Response(200, json=dict(id=7, full_name="widgets/repo", private=False))
        if path in LISTS:
            pages = self.pages[LISTS[path]]
            page = int(request.url.params["page"])
            return httpx.Response(200, json=pages[page - 1] if page <= len(pages) else [])
        number = int(path.removeprefix("pulls/"))
        return httpx.Response(200, json=_item(number))

    def gets(self, suffix):
        return [
            request
            for request in self.requests
            if request.method == "GET" and request.url.path.endswith(suffix)
        ]


def _item(number, *, pull=False):
    data = dict(number=number, title=f"item {number}", created_at=LATER, updated_at=LATER)
    return data | ({"pull_request": {}} if pull else {})


def _comment(ident, number=1):
    return dict(
        id=ident,
        issue_url=f"https://api.github.com/repos/widgets/repo/issues/{number}",
        body=f"comment {ident}",
        created_at=LATER,
        updated_at=LATER,
    )


@pytest.fixture
def env(monkeypatch, keys, tmp_path, caplog):
    """A current record that holds one repository with no sealed token, a code host
    for it and the key file an operator mounts."""
    (private, public), _ = keys
    key_file = tmp_path / "application.pem"
    key_file.write_text(private)
    ch = RecordingCH()
    host = Host(public)
    state = SimpleNamespace(
        ch=ch,
        host=host,
        key_file=key_file,
        version=app.SCHEMA_VERSION,
        said=[],
        seed=None,
        caplog=caplog,
    )
    ticks = iter(range(1, 10_000))

    def repository(sql, params):
        rows = [
            row
            for row in ch.inserted("feed_repositories")
            if row["repository"].lower() == params["repo"].lower()
        ]
        return rows[-1:]

    def owner(sql, params):
        return [dict(org="team", owner_uuid=OWNER, schema_version=state.version)]

    ch.on("FROM feed_owner", owner)
    ch.on("FROM system.databases", [{"id": TARGET}])
    ch.on("FROM feed_repositories FINAL", repository)
    ch.on("AS now_ms", lambda sql, params: [{"now_ms": NOW_MS + next(ticks), "prior_ms": 0}])
    ch.on("AS ms", [{"ms": NOW_MS}])
    ch.on("FROM feed_providers FINAL", [{"provider": "github"}])
    # What a turn composes its documents from: the issues it wrote, with no comment.
    ch.on(
        "FROM feed_issues FINAL",
        lambda sql, params: [
            row for row in ch.inserted("feed_issues") if row["number"] in params["numbers"]
        ],
    )
    ch.on("FROM feed_comments FINAL", [])
    # The record ignores no label and no login.
    ch.on("FROM feed_filters FINAL", [])

    @asynccontextmanager
    async def fence(name, **kwargs):
        yield lambda uncertain: None

    async def pace(seconds):
        return None

    http = httpx.AsyncClient(transport=httpx.MockTransport(host))
    monkeypatch.setattr(client, "get_client", lambda: http)
    monkeypatch.setattr(client.asyncio, "sleep", pace)
    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app, "resealed", lambda purpose, enc: None)
    monkeypatch.setattr(app, "seal", lambda purpose, plain: f"sealed({plain})")
    monkeypatch.setattr(
        app, "unseal", lambda purpose, enc: enc.removeprefix("sealed(").removesuffix(")")
    )
    caplog.set_level(logging.DEBUG)
    # The server's logging setup holds this logger at WARNING once its entry module is imported.
    caplog.set_level(logging.DEBUG, logger="httpx")
    return state


async def _seed(env, **changes):
    cursors = {stream: CURSOR.isoformat() for stream in client.STREAMS}
    env.seed = app.identity("team") | dict(
        repository="widgets/repo",
        repository_id=7,
        owner_uuid=uuid.UUID(OWNER),
        token_enc="",
        is_private=0,
        available=1,
        visible_until=NOW + timedelta(seconds=app.VISIBILITY_TTL_S),
        cursors=json.dumps(cursors),
        max_pages=5,
        revision=uuid.uuid4(),
    )
    env.seed |= changes
    await env.ch.insert("feed_repositories", [env.seed])
    return env.seed


def _application(env, **changes):
    args = dict(app_id="app-7", installation_id="42", app_key_file=str(env.key_file)) | changes
    return cli._application(argparse.Namespace(**args))


async def _sync(env, application):
    return await app.sync(
        env.ch,
        org="team",
        owner_uuid=OWNER,
        repo="widgets/repo",
        allowed_repos={"widgets/repo"},
        application=application,
        say=env.said.append,
    )


async def _configure(env, application, token=""):
    await app.configure(
        env.ch,
        org="team",
        owner_uuid=OWNER,
        repo="widgets/repo",
        token=token,
        allowed_repos={"widgets/repo"},
        provider_name="github",
        open_repos=set(),
        application=application,
    )


def _current(env):
    return env.ch.inserted("feed_repositories")[-1]


def _untouched(env):
    """Nothing was written after the seeded row: the repository's rows are not hidden."""
    return env.ch.inserted("feed_repositories") == [env.seed] and _current(env)["available"] == 1


@pytest.mark.asyncio
async def test_the_key_is_read_each_run_and_never_written(env, keys, capsys):
    """Fails when a run keeps an earlier run's key, or when the key, an assertion or a
    token reaches a statement's text or parameters, a stored row, a log line, the
    credential's repr or the captured output."""
    (first, _), (second, second_public) = keys
    await _configure(env, _application(env))
    assert _current(env)["token_enc"] == "" and _current(env)["available"] == 1
    # The operator replaces the mounted key: the next run signs with the file as it is.
    env.key_file.write_text(second)
    env.host.public_key = second_public
    env.host.pages["items"] = [[_item(1)]]
    application = _application(env)
    assert await _sync(env, application) == dict(items=1, comments=0, review_comments=0)
    assert env.host.minted == ["minted-token-1", "minted-token-2"]
    assert all(_bearer(request) == "minted-token-2" for request in env.host.requests[-4:])
    stored = env.ch.inserted("feed_repositories")
    assert len(stored) > len(client.STREAMS) and {row["token_enc"] for row in stored} == {""}

    written = repr([(call.sql, call.params, call.table, call.rows) for call in env.ch.calls])
    logged = "\n".join(record.getMessage() for record in env.caplog.records)
    assert "HTTP Request: POST" in logged
    shown = "".join(capsys.readouterr()) + repr(application) + str(application)
    secrets = [*env.host.minted, *env.host.assertions]
    secrets += [line for key in (first, second) for line in key.splitlines()[1:-1]]
    assert len(secrets) > 40
    for text in (written, logged, shown):
        assert not [secret for secret in secrets if secret in text]
    assert not env.said


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permissions",
    [
        {"metadata": "read", "issues": "write"},
        {"metadata": "read", "contents": "admin"},
        {},
        None,
    ],
)
async def test_a_token_with_a_write_permission_is_refused(env, permissions):
    """Fails when a token that can write, or one whose permissions the host did not
    state, is used for any read."""
    await _seed(env)
    env.host.permissions = permissions
    with pytest.raises(FeedInputError, match="read-only"):
        await _sync(env, _application(env))
    with pytest.raises(FeedInputError, match="read-only"):
        await _configure(env, _application(env))
    assert [request.method for request in env.host.requests] == ["POST", "POST"]
    assert _untouched(env)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        (dict(app_key_file="missing.pem"), "key file is missing, unreadable or empty"),
        (dict(app_key_file=""), "--app-key-file"),
        (dict(app_id=""), "--app-id"),
        (dict(installation_id=""), "--installation-id"),
        (dict(installation_id="forty-two"), "installation id"),
        (dict(installation_id="0"), "installation id"),
    ],
)
async def test_a_missing_key_file_fails_before_any_request_and_hides_nothing(
    env, monkeypatch, tmp_path, changes, refusal
):
    """Fails when a run with a missing key file or id connects, sends a request or
    writes the repository's row."""
    from server.core import ch
    from server.settings import settings

    await _seed(env)
    for name in ("APP_ID", "INSTALLATION_ID", "APP_KEY_FILE"):
        monkeypatch.delenv(f"LOOM_TRACKER_FEED_{name}", raising=False)
    connect = AsyncMock()
    monkeypatch.setattr(settings, "tracker_org", "team")
    monkeypatch.setattr(ch, "get_client", connect)
    values = dict(app_id="app-7", installation_id="42", app_key_file=str(env.key_file)) | changes
    if values["app_key_file"] == "missing.pem":
        values["app_key_file"] = str(tmp_path / "missing.pem")
    args = argparse.Namespace(feed_command="sync", org="team", token_env=None, **values)
    with pytest.raises(FeedInputError, match=refusal):
        await cli._run(args)
    connect.assert_not_called()
    assert not env.host.requests and _untouched(env)


@pytest.mark.asyncio
async def test_an_unusable_key_or_an_absent_one_fails_before_any_request_and_hides_nothing(env):
    """Fails when a key that cannot sign, or a repository with no sealed token synced
    without the application values, sends a request or hides the repository."""
    await _seed(env)
    env.key_file.write_text("not a private key")
    with pytest.raises(FeedInputError, match="cannot sign"):
        await _sync(env, _application(env))
    with pytest.raises(FeedInputError, match="no sealed token"):
        await _sync(env, None)
    env.key_file.write_text("")
    with pytest.raises(FeedInputError, match="key file is missing, unreadable or empty"):
        _application(env)
    assert not env.host.requests and _untouched(env)


@pytest.mark.asyncio
async def test_the_sealed_token_mode_is_unchanged(env):
    """Fails when a run without the application values mints a token, reads with
    anything but the sealed one, or mints after a refusal instead of hiding."""
    env.version = 2
    await _seed(env, token_enc=f"sealed({SEALED})")
    env.host.pages["items"] = [[_item(1)]]
    assert await _sync(env, None) == dict(items=1, comments=0, review_comments=0)
    assert {request.method for request in env.host.requests} == {"GET"}
    assert {_bearer(request) for request in env.host.requests} == {SEALED}
    assert _current(env)["token_enc"] == f"sealed({SEALED})"

    env.host.valid = "replacement-token"
    await _configure(env, None, token="replacement-token")
    assert _current(env)["token_enc"] == "sealed(replacement-token)"
    env.host.revoke_at = [lambda request: request.url.path.endswith("/issues/comments")]
    with pytest.raises(client.FeedProviderError, match="http_401"):
        await _sync(env, None)
    assert not env.host.minted and not env.said
    assert _current(env)["available"] == 0 and _current(env)["visible_until"] == app.domain.EPOCH


@pytest.mark.asyncio
async def test_a_job_one_version_behind_refuses_the_record(env, monkeypatch):
    """Fails when a build whose newest version is 2 reads a version-3 record: it would
    take the repository with no sealed token for a revoked one and hide its rows."""
    await _seed(env)
    monkeypatch.setattr(app, "SCHEMA_VERSION", 2)
    with pytest.raises(FeedInputError, match="another deployment or schema"):
        await _sync(env, None)
    with pytest.raises(FeedInputError, match="another deployment or schema"):
        await _configure(env, None, token=SEALED)
    assert not env.host.requests and _untouched(env)


@pytest.mark.asyncio
async def test_a_record_ahead_of_the_build_is_refused(env):
    """Fails when a build accepts a version it cannot upgrade to."""
    await _seed(env)
    env.version = app.SCHEMA_VERSION + 1
    with pytest.raises(FeedInputError, match="another deployment or schema"):
        await _sync(env, _application(env))
    assert not env.host.requests and _untouched(env)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
async def test_initialize_upgrades_a_version_2_record(env, monkeypatch, version):
    """Fails when `init` leaves an older record's version, writes the marker before a
    table, or rewrites a record that is current."""
    assert app.SCHEMA_VERSION == 5
    env.version = version
    events = []

    def insert(table, rows):
        events.append((table, rows[0]["schema_version"]))
        env.version = rows[0]["schema_version"]

    ch = SimpleNamespace(
        execute=AsyncMock(side_effect=lambda sql: events.append(sql.split(" (")[0])),
        insert=AsyncMock(side_effect=insert),
    )
    monkeypatch.setattr(
        app.store, "objects", AsyncMock(return_value=[{"name": n} for n in app.store.TABLES])
    )
    monkeypatch.setattr(
        app.store, "owner_marker", AsyncMock(return_value=app.store.owner_tag("team", OWNER))
    )
    monkeypatch.setattr(app.store, "database_uuid", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(app.store, "owner", lambda ch: _owner(env))
    await app.initialize(ch, "team", OWNER)
    marker = ("feed_owner", 5)
    assert events.count(marker) == int(version != 5)
    assert env.version == 5 and await app.require_owner(ch, "team", OWNER) == 5
    if version != 5:
        assert events[-1] == marker and len(events) == len(app.store.statements()) + 1


async def _owner(env):
    return dict(org="team", owner_uuid=OWNER, schema_version=env.version)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["a pull request of an items page", "a comments page"])
async def test_a_refused_token_mid_sync_is_minted_once_and_the_run_resumes_from_its_cursor(
    env, refused
):
    """Fails on a second mint, on a scan that drops its cursor and reads the repository
    from its first page, on a stream read again after it was published, or on a lost row."""
    await _seed(env)
    env.host.pages["items"] = [[_item(1), _item(2, pull=True), _item(3, pull=True)]]
    env.host.pages["comments"] = [[_comment(n) for n in range(1, 101)], [_comment(101)]]
    if refused == "a pull request of an items page":
        env.host.revoke_at = [lambda request: request.url.path.endswith("/pulls/3")]
    else:
        env.host.revoke_at = [
            lambda request: (
                request.url.path.endswith("/issues/comments") and request.url.params["page"] == "2"
            )
        ]
    counts = await _sync(env, _application(env))
    assert counts == dict(items=3, comments=101, review_comments=0)
    assert env.host.minted == ["minted-token-1", "minted-token-2"]

    lists = [request for suffix in LISTS for request in env.host.gets("/" + suffix)]
    assert {request.url.params["since"] for request in lists} == {SINCE}
    pages = {
        stream: [request.url.params["page"] for request in env.host.gets("/" + suffix)]
        for suffix, stream in LISTS.items()
    }
    if refused == "a pull request of an items page":
        assert pages == dict(items=["1", "1"], comments=["1", "2"], review_comments=["1"])
    else:
        assert pages == dict(items=["1"], comments=["1", "2", "1", "2"], review_comments=["1"])
    # The refused token's observation publishes nothing: the repository is observed again.
    assert len(env.host.gets("/repos/widgets/repo")) == len(client.STREAMS) + 1

    assert [row["number"] for row in env.ch.inserted("feed_issues")] == [1]
    assert [row["number"] for row in env.ch.inserted("feed_prs")] == [2, 3]
    assert [row["comment_id"] for row in env.ch.inserted("feed_comments")] == list(range(1, 102))
    cursors = json.loads(_current(env)["cursors"])
    assert cursors["items"] == cursors["comments"] == LATER
    assert cursors["review_comments"] == CURSOR.isoformat()
    assert _current(env)["available"] == 1 and _current(env)["token_enc"] == ""


@pytest.mark.asyncio
async def test_a_second_refusal_fails_the_run_without_a_third_token(env):
    """Fails when a run mints more than twice, or goes on after its second refusal."""
    await _seed(env)
    env.host.pages["items"] = [[_item(1)]]
    env.host.revoke_at = [
        lambda request: request.url.path.endswith("/issues"),
        lambda request: request.url.path.endswith("/issues/comments"),
    ]
    with pytest.raises(client.FeedProviderError, match="http_401"):
        await _sync(env, _application(env))
    assert env.host.minted == ["minted-token-1", "minted-token-2"]
    assert not env.host.gets("/pulls/comments")
    # The items stream was published; the refused comments scan hides the repository.
    assert [row["number"] for row in env.ch.inserted("feed_issues")] == [1]
    assert _current(env)["available"] == 0


@pytest.mark.asyncio
async def test_the_application_values_win_over_a_sealed_token_and_the_run_says_so_once(env):
    """Fails when a run given both reads with the sealed token, says nothing, or says
    it once a stream."""
    await _seed(env, token_enc=f"sealed({SEALED})")
    assert await _sync(env, _application(env)) == dict(items=0, comments=0, review_comments=0)
    assert {_bearer(request) for request in env.host.requests[1:]} == {"minted-token-1"}
    assert env.said == ["application key in use: the repository's sealed token is not read"]
    # Nothing about the application is stored, and the sealed token stays for a later run.
    assert _current(env)["token_enc"] == f"sealed({SEALED})"


@pytest.mark.asyncio
async def test_an_application_key_needs_a_version_3_record_and_a_github_repository(
    env, monkeypatch
):
    """Fails when a repository with no sealed token is written into a record an older
    job still reads, or when a provider that mints nothing is given the values."""
    env.version = 2
    with pytest.raises(FeedInputError, match="rerun init"):
        await _configure(env, _application(env))
    env.version = 3
    spec = app._PROVIDERS["linear"]
    monkeypatch.setitem(app._PROVIDERS, "github", spec)
    await _seed(env, token_enc="sealed(linear-key)")
    with pytest.raises(FeedInputError, match="GitHub repositories only"):
        await _sync(env, _application(env))
    with pytest.raises(FeedInputError, match="GitHub repositories only"):
        await _configure(env, _application(env))
    assert not env.host.requests and _untouched(env)


def _parse(*argv):
    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers(dest="command"))
    return parser.parse_args(["tracker-feed", *argv])


@pytest.mark.parametrize("command", ["configure", "sync"])
def test_the_application_values_are_flags_or_environment_values(env, monkeypatch, command):
    """Fails when `configure` or `sync` lacks a flag, ignores its variable, or lets the
    variable win over the flag."""
    base = [command, "--org", "team", "--writer-user", "w", "--source", "s", "--repo", "w/r"]
    for name in ("APP_ID", "INSTALLATION_ID", "APP_KEY_FILE"):
        monkeypatch.delenv(f"LOOM_TRACKER_FEED_{name}", raising=False)
    assert cli._application(_parse(*base)) is None
    monkeypatch.setenv("LOOM_TRACKER_FEED_APP_ID", "from-environment")
    monkeypatch.setenv("LOOM_TRACKER_FEED_INSTALLATION_ID", "41")
    monkeypatch.setenv("LOOM_TRACKER_FEED_APP_KEY_FILE", str(env.key_file))
    application = cli._application(_parse(*base))
    assert (application.app_id, application.installation_id) == ("from-environment", 41)
    assert application.key == env.key_file.read_text()
    flags = ["--app-id", "app-7", "--installation-id", "42", "--app-key-file", str(env.key_file)]
    application = cli._application(_parse(*base, *flags))
    assert (application.app_id, application.installation_id) == ("app-7", 42)
    assert not hasattr(_parse("init", *base[1:5], "--host", "h", "--database", "d"), "app_id")


def test_configure_says_that_a_token_given_beside_the_application_values_is_not_sealed(
    env, monkeypatch, capsys
):
    """Fails when `configure` given a token and the application values seals no token
    without a line that names the variable, quotes the token, or says the line when no
    token was given."""
    base = ["configure", "--org", "team", "--writer-user", "w", "--source", "s", "--repo", "w/r"]
    application = _application(env)
    default = "LOOM_TRACKER_FEED_GITHUB_TOKEN"
    monkeypatch.delenv(default, raising=False)
    monkeypatch.setenv("OTHER_TOKEN", SEALED)

    def said(*flags):
        assert cli._configured_token(_parse(*base, *flags), application) == ""
        return capsys.readouterr().err

    line = "tracker feed: application key in use: {} is not read and no token is sealed\n"
    assert said() == ""
    assert said("--read-only-token") == line.format(default)
    assert said("--token-env", "OTHER_TOKEN") == line.format("OTHER_TOKEN")
    monkeypatch.setenv(default, SEALED)
    assert said() == line.format(default)
