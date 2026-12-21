"""Operator errors stay actionable without exposing database credentials."""

import argparse
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.cli import tracker_feed as cli
from server.core.github_values import FeedInputError
from server.tracker.app import registry_sources


@pytest.fixture(autouse=True)
def _no_registry_read(monkeypatch):
    """A run re-reads the self-service registry once connected; these fakes hold no row."""
    monkeypatch.setattr(registry_sources, "refresh_db_sources", AsyncMock(return_value=[]))


@pytest.fixture
def native_lifetime(monkeypatch):
    from server.core import retirement
    from server.core.model_work_gate import ModelWorkGate
    from server.insights.app import provider_command

    gate = retirement.get_gate()
    model_gate = ModelWorkGate()
    finishes = []

    async def enroll():
        gate.enrolled = True

    async def finish():
        finishes.append(gate.enrolled)
        gate.stopped()

    # These store-admission cases keep the real owner contexts with fake native I/O.
    monkeypatch.setattr(provider_command, "register_process", enroll)
    monkeypatch.setattr(provider_command, "load_active_configuration", AsyncMock())
    monkeypatch.setattr(provider_command, "_adopt_overrides", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_command, "_finish_participant", finish)
    monkeypatch.setattr(provider_command, "get_model_work_gate", lambda: model_gate)
    return SimpleNamespace(gate=gate, finishes=finishes)


def test_missing_credential_names_only_the_environment_variable(monkeypatch):
    monkeypatch.delenv("FEED_TEST_MISSING_SECRET", raising=False)
    with pytest.raises(FeedInputError, match="FEED_TEST_MISSING_SECRET"):
        cli._environment("FEED_TEST_MISSING_SECRET")


@pytest.mark.asyncio
async def test_deployment_connect_failure_still_disconnects(monkeypatch):
    from server.cli._ch import ClickHouseUnreachable
    from server.core import ch

    deployment = SimpleNamespace(
        connected=False, connect=AsyncMock(side_effect=OSError("failed")), disconnect=AsyncMock()
    )
    monkeypatch.setattr(ch, "get_client", lambda: deployment)
    with pytest.raises(ClickHouseUnreachable, match="failed"):
        await cli._run(SimpleNamespace(feed_command="init", org="team"))
    deployment.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_record_connect_failure_still_disconnects(monkeypatch):
    from server.cli import _ch
    from server.core import ch, hosts

    client = SimpleNamespace(
        connect=AsyncMock(side_effect=OSError("failed")), disconnect=AsyncMock()
    )
    monkeypatch.setattr(ch, "ExternalCHClient", lambda **kwargs: client)
    monkeypatch.setattr(hosts, "vet_host", AsyncMock(return_value=("", "203.0.113.1")))
    monkeypatch.setenv("FEED_TEST_WRITER_PASSWORD", "secret")
    endpoint = SimpleNamespace(host="record.example", database="record", port=8443, secure=True)
    args = SimpleNamespace(
        org="team", writer_user="writer", writer_password_env="FEED_TEST_WRITER_PASSWORD"
    )
    deployment = SimpleNamespace()
    monkeypatch.setattr(_ch, "connect_checked", AsyncMock())
    with pytest.raises(OSError):
        await cli._connection(args, endpoint, deployment)
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grant",
    [
        "GRANT ALL ON *.* TO writer",
        "GRANT INSERT ON loom.* TO writer",
        "GRANT broad_role TO writer",
    ],
)
async def test_record_connection_refuses_broad_or_role_writer_grants(monkeypatch, grant):
    from server.cli import _ch
    from server.core import ch, hosts

    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        query_all=AsyncMock(return_value=[{"grant": grant}]),
    )
    monkeypatch.setattr(ch, "ExternalCHClient", lambda **kwargs: client)
    monkeypatch.setattr(hosts, "vet_host", AsyncMock(return_value=("", "203.0.113.1")))
    monkeypatch.setenv("FEED_TEST_WRITER_PASSWORD", "secret")
    endpoint = SimpleNamespace(host="record.example", database="record", port=8443, secure=True)
    args = SimpleNamespace(
        org="team", writer_user="writer", writer_password_env="FEED_TEST_WRITER_PASSWORD"
    )
    deployment = SimpleNamespace()
    monkeypatch.setattr(_ch, "connect_checked", AsyncMock())
    with pytest.raises(FeedInputError, match="writer grants"):
        await cli._connection(args, endpoint, deployment)
    client.disconnect.assert_awaited_once()


def test_unexpected_failure_does_not_print_secret(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run", AsyncMock(side_effect=OSError("password=secret")))
    assert cli._command(SimpleNamespace()) == 1
    assert capsys.readouterr().err == "tracker feed refused: OSError\n"


@pytest.mark.parametrize(
    "kind,text",
    [
        ("FeedProviderError", "Linear feed RateLimited"),
        ("FeedTokenRefused", "Linear feed CredentialRefused"),
    ],
)
def test_a_provider_failure_prints_its_fixed_text(monkeypatch, capsys, kind, text):
    from server.clients import github_feed

    failure = getattr(github_feed, kind)(text)
    monkeypatch.setattr(cli, "_run", AsyncMock(side_effect=failure))
    assert cli._command(SimpleNamespace()) == 1
    assert capsys.readouterr().err == f"tracker feed refused: {text}\n"


def test_a_source_of_the_same_name_in_another_org_is_not_the_org_s(monkeypatch):
    """`--source` names a source of `--org`: another org's source of that name is none."""
    from server.settings import settings
    from server.tracker.domain import sources
    from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

    configured = tracker_sources_json({"acme/OPS": "open"}, org="acme", source="feed")
    monkeypatch.setattr(settings, "tracker_sources_json", configured)
    monkeypatch.setattr(
        settings, "tracker_credentials_json", tracker_credentials_json(source="feed")
    )
    sources.reset_for_tests()
    with pytest.raises(FeedInputError, match="'feed' is not a tracker source of org 'other'"):
        cli._registered(SimpleNamespace(org="other", source="feed", writer_user="writer"))
    endpoint, allowed, open_repos, reader = cli._registered(
        SimpleNamespace(org="acme", source="feed", writer_user="writer")
    )
    assert (endpoint.key, allowed, open_repos, reader) == ("feed", {"acme/OPS"}, {"acme/OPS"}, "ro")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "engine",
    [
        "",
        "ReplacingMergeTree",
        "SharedReplacingMergeTree",
        "ReplicatedReplacingMergeTree",
        "Distributed",
        "UnknownEngine",
    ],
)
async def test_writer_refuses_record_engines_without_acknowledged_read_consistency(engine):
    from server.tracker.store import github_feed as store

    async def query_all(sql, params=None):
        if sql.startswith("SHOW GRANTS"):
            return [
                {
                    "grant": "GRANT SELECT, INSERT, CREATE TABLE, CREATE VIEW ON team_record.* TO writer"
                }
            ]
        assert params == {"tables": list(store.TABLES), "limit": len(store.TABLES)}
        assert "database = currentDatabase()" in sql
        return [{"name": "feed_repositories", "engine": engine}] if engine else []

    client = SimpleNamespace(query_all=query_all)
    if engine in {"", "ReplacingMergeTree", "SharedReplacingMergeTree"}:
        await cli._validate_writer(client, "team_record")
    else:
        with pytest.raises(FeedInputError, match="unsupported feed record table engine"):
            await cli._validate_writer(client, "team_record")


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["authority", "cell"])
async def test_init_refuses_deployment_admission_before_record_or_write(
    monkeypatch, refusal, native_lifetime
):
    from server.cli import _ch
    from server.core import ch, pg, pg_profile
    from server.tracker.app import github_feed as feed
    from server.tracker.store import github_feed as store

    deployment = SimpleNamespace(connected=False, connect=AsyncMock(), disconnect=AsyncMock())
    record = SimpleNamespace(disconnect=AsyncMock())
    admission_error = (
        OSError("wrong deployment") if refusal == "authority" else _ch.OrgNotHeld("not held")
    )
    authority = AsyncMock(side_effect=admission_error if refusal == "authority" else None)
    held = AsyncMock(side_effect=admission_error if refusal == "cell" else None)
    monkeypatch.setattr(ch, "get_client", lambda: deployment)
    monkeypatch.setattr(pg_profile, "check_configured", authority)
    monkeypatch.setattr(_ch, "check_orgs", held)
    monkeypatch.setattr(pg, "close_pool", AsyncMock())
    owner = AsyncMock(return_value="owner")
    monkeypatch.setattr(store, "database_uuid", owner)
    external = AsyncMock(return_value=record)
    monkeypatch.setattr(cli, "_connection", external)
    initialize = AsyncMock()
    monkeypatch.setattr(feed, "initialize", initialize)
    args = SimpleNamespace(
        feed_command="init",
        org="team",
        host="record.example",
        port=8443,
        insecure=False,
        database="record",
    )

    with pytest.raises(type(admission_error), match=str(admission_error)):
        await cli._run(args)

    authority.assert_awaited_once_with(deployment)
    if refusal == "cell":
        held.assert_awaited_once_with(("team",))
    else:
        held.assert_not_awaited()
    owner.assert_not_awaited()
    external.assert_not_awaited()
    initialize.assert_not_awaited()
    deployment.disconnect.assert_awaited()


@pytest.mark.asyncio
async def test_init_checks_actual_deployment_before_external_record_and_closes_both(
    monkeypatch, native_lifetime
):
    from server.cli import _ch
    from server.core import ch, hosts, pg, pg_profile
    from server.tracker.app import github_feed as feed
    from server.tracker.store import github_feed as store

    events = []
    deployment = SimpleNamespace(connected=False)

    async def deployment_connect():
        events.append("deployment connect")
        deployment.connected = True

    async def deployment_disconnect():
        events.append("deployment disconnect")

    async def authority(client):
        assert client is deployment
        events.append("authority")

    async def held(orgs):
        assert orgs == ("team",)
        events.append("held")

    async def record_connect():
        events.append("record connect")

    async def record_disconnect():
        events.append("record disconnect")

    async def owner(client):
        assert client is deployment
        events.append("owner")
        return "owner"

    async def vet(*args, **kwargs):
        events.append("vet")
        return "", "203.0.113.1"

    deployment.connect = AsyncMock(side_effect=deployment_connect)
    deployment.disconnect = AsyncMock(side_effect=deployment_disconnect)
    record = SimpleNamespace(
        connect=AsyncMock(side_effect=record_connect),
        disconnect=AsyncMock(side_effect=record_disconnect),
    )
    checked = AsyncMock(side_effect=authority)
    monkeypatch.setattr(ch, "get_client", lambda: deployment)
    monkeypatch.setattr(ch, "ExternalCHClient", lambda **kwargs: record)
    monkeypatch.setattr(pg_profile, "check_configured", checked)
    monkeypatch.setattr(_ch, "check_orgs", AsyncMock(side_effect=held))
    close_pool = AsyncMock()
    monkeypatch.setattr(pg, "close_pool", close_pool)
    monkeypatch.setattr(hosts, "vet_host", AsyncMock(side_effect=vet))
    monkeypatch.setattr(store, "database_uuid", AsyncMock(side_effect=owner))
    validated = AsyncMock()
    monkeypatch.setattr(cli, "_validate_writer", validated)
    initialize = AsyncMock()
    monkeypatch.setattr(feed, "initialize", initialize)
    monkeypatch.setenv("FEED_TEST_WRITER_PASSWORD", "secret")
    args = SimpleNamespace(
        feed_command="init",
        org="team",
        host="record.example",
        port=8443,
        insecure=False,
        database="record",
        writer_user="writer",
        writer_password_env="FEED_TEST_WRITER_PASSWORD",
    )

    assert await cli._run(args) == {"initialized": True}

    assert checked.await_count >= 1
    assert all(call.args == (deployment,) for call in checked.await_args_list)
    assert events.index("authority") < events.index("held") < events.index("owner")
    assert events.index("owner") < events.index("vet") < events.index("record connect")
    validated.assert_awaited_once_with(record, "record")
    initialize.assert_awaited_once_with(record, "team", "owner")
    record.connect.assert_awaited_once()
    record.disconnect.assert_awaited_once()
    deployment.disconnect.assert_awaited_once()
    assert native_lifetime.finishes == [True]
    assert native_lifetime.gate.closed
    # The participant teardown owns terminal PG closure; the outer wrapper must not wait again.
    close_pool.assert_not_awaited()
    assert events[-2:] == ["record disconnect", "deployment disconnect"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["authority", "cell"])
async def test_external_record_connect_refuses_unadmitted_deployment(monkeypatch, refusal):
    from server.cli import _ch
    from server.core import pg, pg_profile

    deployment = SimpleNamespace(connected=True, disconnect=AsyncMock())
    record = SimpleNamespace(connect=AsyncMock())
    error = OSError("wrong deployment") if refusal == "authority" else _ch.OrgNotHeld("not held")
    authority = AsyncMock(side_effect=error if refusal == "authority" else None)
    held = AsyncMock(side_effect=error if refusal == "cell" else None)
    close_pool = AsyncMock()
    monkeypatch.setattr(pg_profile, "check_configured", authority)
    monkeypatch.setattr(_ch, "check_orgs", held)
    monkeypatch.setattr(pg, "close_pool", close_pool)

    with pytest.raises(type(error), match=str(error)):
        await _ch.connect_external(record, deployment=deployment, orgs=("team",))

    authority.assert_awaited_once_with(deployment)
    if refusal == "cell":
        held.assert_awaited_once_with(("team",))
    else:
        held.assert_not_awaited()
    record.connect.assert_not_awaited()
    deployment.disconnect.assert_awaited_once()
    close_pool.assert_awaited_once()


def _parse(*argv):
    import argparse

    parser = argparse.ArgumentParser()
    cli.register_tracker_feed(parser.add_subparsers(dest="command"))
    return parser.parse_args(["tracker-feed", *argv])


@pytest.mark.parametrize(
    ("flags", "repo", "rebuild"),
    [(["--repo", "team/project", "--rebuild"], "team/project", True), ([], None, False)],
)
def test_documents_passes_its_flags_to_the_feed_and_prints_the_report(
    monkeypatch, capsys, native_lifetime, flags, repo, rebuild
):
    from server.cli import _ch
    from server.core import ch, pg, pg_profile
    from server.tracker.app import github_feed as feed
    from server.tracker.store import github_feed as store

    deployment = SimpleNamespace(connected=False, connect=AsyncMock(), disconnect=AsyncMock())
    record = SimpleNamespace(disconnect=AsyncMock())
    endpoint = SimpleNamespace(host="record.example", database="record", port=8443, secure=True)
    allowed = {"team/project", "team/other"}
    monkeypatch.setattr(ch, "get_client", lambda: deployment)
    monkeypatch.setattr(pg_profile, "check_configured", AsyncMock())
    monkeypatch.setattr(_ch, "check_orgs", AsyncMock())
    monkeypatch.setattr(pg, "close_pool", AsyncMock())
    monkeypatch.setattr(store, "database_uuid", AsyncMock(return_value="owner"))
    registered = Mock(return_value=(endpoint, allowed, set(), "reader"))
    monkeypatch.setattr(cli, "_registered", registered)
    connection = AsyncMock(return_value=record)
    monkeypatch.setattr(cli, "_connection", connection)
    report = {
        "schema_version": 4,
        "repositories": {"team/project": {"rebuild_cursor": 500, "documents": 3}},
    }
    documents = AsyncMock(return_value=report)
    monkeypatch.setattr(feed, "documents", documents)
    # Only a sync reports how it ended.
    run_report = AsyncMock()
    monkeypatch.setattr(cli, "_report", run_report)
    # The command takes no application value and reads no key file.
    application = Mock()
    monkeypatch.setattr(cli, "_application", application)

    args = _parse(
        "documents", "--org", "team", "--writer-user", "writer", "--source", "feed", *flags
    )
    assert args.func(args) == 0

    registered.assert_called_once_with(args)
    connection.assert_awaited_once_with(args, endpoint, deployment)
    documents.assert_awaited_once_with(
        record, org="team", owner_uuid="owner", repo=repo, allowed_repos=allowed, rebuild=rebuild
    )
    application.assert_not_called()
    run_report.assert_not_awaited()
    assert capsys.readouterr().out == (
        '{"repositories": {"team/project": {"documents": 3, "rebuild_cursor": 500}}, '
        '"schema_version": 4}\n'
    )
    record.disconnect.assert_awaited_once()
    deployment.disconnect.assert_awaited()


def test_configure_provider_selects_the_default_credential_variable():
    base = ["configure", "--org", "acme", "--writer-user", "w", "--source", "s"]
    github = _parse(*base, "--repo", "acme/widgets")
    linear = _parse(*base, "--repo", "acme/ENG", "--provider", "linear")
    assert (github.provider, github.token_env) == ("github", None)
    assert (linear.provider, linear.token_env) == ("linear", None)
    with pytest.raises(SystemExit):
        _parse(*base, "--repo", "acme/ENG", "--provider", "other")
    # Sync reads the provider from the record.
    assert not hasattr(_parse("sync", *base[1:], "--repo", "acme/ENG"), "provider")


def test_registered_source_reports_repositories_in_standard_namespaces(monkeypatch):
    from server.tracker.domain import sources

    entries = {
        "open": sources.NamespaceEntry("acme", "open", "feed", ("acme/OPS",), False),
        "closed": sources.NamespaceEntry("acme", "closed", "feed", ("acme/ENG",), True),
        "elsewhere": sources.NamespaceEntry("acme", "elsewhere", "other", ("acme/HR",), False),
    }
    endpoint = SimpleNamespace(mapping_json="")
    monkeypatch.setattr(sources, "key_for", lambda org, name: name if org == "acme" else None)
    monkeypatch.setattr(sources, "endpoint", lambda key: endpoint)
    monkeypatch.setattr(sources, "credentials_for", lambda key: ("reader", "secret"))
    monkeypatch.setattr(sources, "namespace_entries_for", lambda org: entries)
    args = SimpleNamespace(org="acme", source="feed", writer_user="writer")
    assert cli._registered(args) == (
        endpoint,
        {"acme/OPS", "acme/ENG"},
        {"acme/OPS"},
        "reader",
    )


@pytest.mark.parametrize(
    ("provider", "named", "read"),
    [
        ("github", None, "LOOM_TRACKER_FEED_GITHUB_TOKEN"),
        ("linear", None, "LOOM_TRACKER_FEED_LINEAR_API_KEY"),
        ("linear", "OWN_KEY", "OWN_KEY"),
    ],
)
def test_configure_reads_the_provider_s_credential_variable_unless_one_is_named(
    provider, named, read
):
    args = SimpleNamespace(provider=provider, token_env=named)
    assert cli._token_variable(args) == read


def test_tracker_feed_help_describes_every_command_and_argument():
    root = argparse.ArgumentParser(prog="loom")
    cli.register_tracker_feed(root.add_subparsers(dest="command"))
    feed = root._subparsers._group_actions[0].choices["tracker-feed"]
    feed_commands = next(a for a in feed._actions if isinstance(a, argparse._SubParsersAction))

    assert [c.dest for c in feed_commands._choices_actions if c.help] == [
        "init",
        "configure",
        "sync",
        "documents",
        "ignore",
    ]
    for name, command in feed_commands.choices.items():
        for action in command._actions:
            if isinstance(action, argparse._HelpAction):
                continue
            assert action.help, f"tracker-feed {name} {action.option_strings} has no help"
