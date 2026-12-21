"""Operator-scheduled import into a team's dedicated tracker database."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.core.github_values import FeedInputError
from server.core.retirement import unfinished

if TYPE_CHECKING:
    from server.clients.github_feed import Application

_TOKEN_ENV = {
    "github": "LOOM_TRACKER_FEED_GITHUB_TOKEN",
    "linear": "LOOM_TRACKER_FEED_LINEAR_API_KEY",
}
# The application values of configure and sync: each is its flag, else its variable.
_APPLICATION = {
    "app_id": ("--app-id", "LOOM_TRACKER_FEED_APP_ID"),
    "installation_id": ("--installation-id", "LOOM_TRACKER_FEED_INSTALLATION_ID"),
    "app_key_file": ("--app-key-file", "LOOM_TRACKER_FEED_APP_KEY_FILE"),
}
_APPLICATION_HELP = (
    "Mint a short-lived installation token from an application key file at each run. "
    "Nothing about the application is stored."
)


def _token_variable(args: argparse.Namespace) -> str:
    """The credential variable configure reads: the one named, else the provider's."""
    return args.token_env or _TOKEN_ENV[args.provider]


def _application(args: argparse.Namespace) -> Application | None:
    """The application whose key mints this run's token, with the key file's text as it
    is now; None when no application value is given."""
    from server.clients.github_feed import Application

    values = {
        name: getattr(args, name) or os.environ.get(variable, "")
        for name, (_flag, variable) in _APPLICATION.items()
    }
    if not any(values.values()):
        return None
    missing = [flag for name, (flag, _variable) in _APPLICATION.items() if not values[name]]
    if missing:
        raise FeedInputError("an application key needs three values; missing: " + " ".join(missing))
    installation = values["installation_id"]
    if not (installation.isascii() and installation.isdecimal() and 0 < int(installation) < 2**64):
        raise FeedInputError("installation id must be a positive number")
    try:
        key = Path(values["app_key_file"]).read_text(encoding="utf-8")
    except (OSError, ValueError):
        key = ""
    if not key.strip():
        raise FeedInputError(
            f"application key file is missing, unreadable or empty: {values['app_key_file']}"
        )
    return Application(values["app_id"], int(installation), key)


def _environment(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise FeedInputError(f"required credential environment variable is empty: {name}")
    return value


def _say(line: str) -> None:
    print(f"tracker feed: {line}", file=sys.stderr)


def _configured_token(args: argparse.Namespace, application: Application | None) -> str:
    """The token configure seals; none with an application, whose values win."""
    if application is None:
        if not args.read_only_token:
            raise FeedInputError("token permission attestation requires --read-only-token")
        return _environment(_token_variable(args))
    variable = _token_variable(args)
    # A token was given too, by a flag or in the variable: say which credential won.
    if args.token_env or args.read_only_token or os.environ.get(variable):
        _say(f"application key in use: {variable} is not read and no token is sealed")
    return ""


def _registered(args: argparse.Namespace) -> tuple[Any, set[str], set[str], str]:
    """The org's registered endpoint of `--source`, its allowlisted repositories, those
    listed in a standard namespace, and its reader."""
    from server.tracker.domain import sources

    key = sources.key_for(args.org, args.source)
    if key is None:
        raise FeedInputError(f"{args.source!r} is not a tracker source of org {args.org!r}")
    endpoint = sources.endpoint(key)
    if endpoint is None or endpoint.mapping_json:
        raise FeedInputError("feed requires a registered source exposing the contract views")
    reader, _password = sources.credentials_for(key)
    if not reader or args.writer_user == reader:
        raise FeedInputError("feed writer and registered reader must be separate credentials")
    entries = [
        entry for entry in sources.namespace_entries_for(args.org).values() if entry.source == key
    ]
    repos = {repo for entry in entries for repo in entry.repos}
    if not repos:
        raise FeedInputError("registered source has no repository allowlist")
    open_repos = {repo for entry in entries if not entry.restricted for repo in entry.repos}
    return endpoint, repos, open_repos, reader


async def _connection(args: argparse.Namespace, endpoint: Any, deployment: Any) -> Any:
    from server.cli._ch import connect_external
    from server.core.ch import ExternalCHClient
    from server.core.hosts import vet_host
    from server.settings import settings

    why, address = await vet_host(
        endpoint.host,
        allow_private=bool(settings.tracker_self_service_allow_private_hosts),
    )
    if why:
        raise FeedInputError("record database host refused")
    if not endpoint.database or endpoint.database in {
        "system",
        "information_schema",
        "INFORMATION_SCHEMA",
    }:
        raise FeedInputError("a dedicated record database is required")
    if not endpoint.secure and not settings.tracker_self_service_allow_private_hosts:
        raise FeedInputError("HTTP requires the development private-host setting")
    client = ExternalCHClient(
        host=endpoint.host,
        address=address,
        port=endpoint.port,
        secure=endpoint.secure,
        database=endpoint.database,
        username=args.writer_user,
        password=_environment(args.writer_password_env),
    )
    try:
        await connect_external(client, deployment=deployment, orgs=(args.org,))
        await _validate_writer(client, endpoint.database)
    except BaseException:  # Keep the opening failure through record cleanup.
        with suppress(BaseException):
            await client.disconnect()
        raise
    return client


async def _validate_writer(client: Any, database: str) -> None:
    from server.tracker.domain.github_feed import writer_grants
    from server.tracker.store import github_feed as store

    for statement in ("SHOW GRANTS", "SHOW GRANTS FINAL"):
        rows = await client.query_all(statement)
        writer_grants([str(next(iter(row.values()))) for row in rows], database)
    if any(
        row["engine"] not in {"ReplacingMergeTree", "SharedReplacingMergeTree"}
        for row in await store.table_engines(client)
    ):
        raise FeedInputError("unsupported feed record table engine; use a dedicated feed record")


async def _work(
    args: argparse.Namespace,
    record: Any,
    owner: str,
    allowed: set[str],
    open_repos: set[str],
    application: Application | None,
) -> dict[str, Any]:
    """Run the command on the connected record and return what it prints."""
    from server.tracker.app import github_feed as feed

    scope = dict(org=args.org, owner_uuid=owner)
    if args.feed_command == "init":
        await feed.initialize(record, args.org, owner)
        return {"initialized": True}
    if args.feed_command == "configure":
        await feed.configure(
            record,
            **scope,
            repo=args.repo,
            token=_configured_token(args, application),
            allowed_repos=allowed,
            provider_name=args.provider,
            open_repos=open_repos,
            max_pages=args.max_pages,
            application=application,
        )
        return {"configured": True}
    if args.feed_command == "documents":
        return await feed.documents(
            record, **scope, repo=args.repo, allowed_repos=allowed, rebuild=args.rebuild
        )
    if args.feed_command == "ignore":
        return await feed.ignore(
            record,
            **scope,
            add={"label": args.label, "login": args.login, "comment_login": args.comment_login},
            remove={
                "label": args.remove_label,
                "login": args.remove_login,
                "comment_login": args.remove_comment_login,
            },
        )
    return await feed.sync(
        record,
        **scope,
        repo=args.repo,
        allowed_repos=allowed,
        application=application,
        say=_say,
    )


def _error_code(exc: Exception) -> str:
    """The code a failed run reports, a member of `FEED_ERROR_CODES`."""
    from server.clients.github_feed import FeedProviderError, FeedTokenRefused
    from server.tracker.domain.github_feed import FeedCapacityError

    codes: tuple[tuple[type[Exception], str], ...] = (
        (FeedTokenRefused, "credential"),  # before its base, FeedProviderError
        (FeedProviderError, "provider"),
        (FeedCapacityError, "capacity"),
        (FeedInputError, "refused"),
        (TimeoutError, "timeout"),
    )
    return next((code for kind, code in codes if isinstance(exc, kind)), "internal")


async def _report(
    args: argparse.Namespace, record: Any, owner: str, failure: Exception | None
) -> None:
    """Record how this sync run ended on its source, for `tracker.source.list`. The row
    holds a provider name, the time and a result code, never the failure's text. The
    run's outcome stands whatever happens here: no Exception leaves."""
    from server.tracker.app import github_feed as feed
    from server.tracker.app.sources import record_feed_run

    provider = ""
    if record is not None:
        try:
            provider = await feed.feed_provider(
                record, org=args.org, owner_uuid=owner, repo=args.repo
            )
        except Exception:  # noqa: BLE001 — the report goes out without the provider
            provider = ""
    try:
        await record_feed_run(
            args.org,
            args.source,
            provider=provider,
            ok=failure is None,
            error="" if failure is None else _error_code(failure),
        )
    except Exception as exc:  # noqa: BLE001 — the run's outcome stands without its report
        _say(f"run not reported: {type(exc).__name__}")


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    from types import SimpleNamespace

    from server.cli._ch import check_acceptance, connect_verified, disconnect
    from server.cli.tracker import resolve_tracker_org
    from server.core.ch import get_client, set_query_tag
    from server.insights.app.provider_command import model_command
    from server.tracker.store import github_feed as store

    # Before any connection: a missing id or key file reads and writes nothing.
    application = _application(args) if args.feed_command in ("configure", "sync") else None
    set_query_tag(f"cli.tracker-feed.{args.feed_command}")
    deployment = get_client()
    record = None
    report = False  # only a sync of a registered source reports how it ended
    try:
        await connect_verified(deployment)
        async with model_command():
            try:
                await resolve_tracker_org(args)
                await check_acceptance(orgs=(args.org,))
                owner = await store.database_uuid(deployment)
                allowed: set[str] = set()
                open_repos: set[str] = set()
                if args.feed_command == "init":
                    endpoint = SimpleNamespace(
                        host=args.host,
                        port=args.port,
                        secure=not args.insecure,
                        database=args.database,
                    )
                else:
                    endpoint, allowed, open_repos, _reader = _registered(args)
                    report = args.feed_command == "sync"
                record = await _connection(args, endpoint, deployment)
                result = await _work(args, record, owner, allowed, open_repos, application)
                if report:
                    await _report(args, record, owner, None)
            except BaseException as exc:  # Keep work failure through the owned record close.
                if report and isinstance(exc, Exception):
                    with suppress(BaseException):
                        await _report(args, record, owner, exc)
                if record is not None:
                    with suppress(BaseException):
                        await record.disconnect()
                raise
            else:
                if record is not None:
                    await record.disconnect()
    except BaseException:  # Keep native work or retirement failure through store cleanup.
        with suppress(BaseException):
            await disconnect(deployment)
        raise
    else:
        await disconnect(deployment)
        return result


def _command(args: argparse.Namespace) -> int:
    try:
        result = asyncio.run(_run(args))
    except Exception as exc:  # operator output must not quote provider or DB content
        if unfinished(exc):
            raise  # `_dispatch` prints it
        from server.clients.github_feed import FeedProviderError
        from server.tracker.domain.github_feed import FeedCapacityError, FeedInputError

        # These errors carry fixed text only: a status or an error class, never a body.
        fixed = (FeedInputError, FeedCapacityError, FeedProviderError)
        detail = str(exc) if isinstance(exc, fixed) else type(exc).__name__
        print(f"tracker feed refused: {detail}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


def _application_arguments(command: argparse.ArgumentParser) -> None:
    group = command.add_argument_group("application key", _APPLICATION_HELP)
    helps = {
        "app_id": "The application's id or client id",
        "installation_id": "The id of the application's installation that holds the repository",
        "app_key_file": "File that holds the application's private key, read at each run",
    }
    for name, (flag, variable) in _APPLICATION.items():
        group.add_argument(flag, help=f"{helps[name]} (or {variable})")


def register_tracker_feed(sub: Any) -> None:
    parser = sub.add_parser(
        "tracker-feed", help="Maintain a team's GitHub or Linear tracker record"
    )
    commands = parser.add_subparsers(dest="feed_command", required=True)
    helps = {
        "init": "Initialize the team's tracker record database",
        "configure": (
            "Enable one allowlisted repository for a source, with a sealed provider token "
            "or an application key"
        ),
        "sync": (
            "Import issues, pull requests and comments from an allowlisted repository "
            "into the tracker record"
        ),
        "documents": (
            "Show the issue documents of the feed; --rebuild composes them again from the "
            "stored rows."
        ),
        "ignore": (
            "Leave out of the feed's documents the issues with these labels, the issues and "
            "comments by the logins of --login, and the comments by the logins of "
            "--comment-login, keeping the issues those logins opened. The tracker's own rows "
            "keep everything."
        ),
    }
    for name in ("init", "configure", "sync", "documents", "ignore"):
        command = commands.add_parser(name, help=helps[name])
        command.add_argument(
            "--org",
            default="",
            help=(
                "Loom organization of the tracker record; the source is this org's "
                "(default: the one org the tracker sources name)"
            ),
        )
        command.add_argument(
            "--writer-user", required=True, help="ClickHouse user that writes the record"
        )
        command.add_argument(
            "--writer-password-env",
            default="LOOM_TRACKER_FEED_WRITER_PASSWORD",
            help=(
                "Environment variable holding the writer's password "
                "(default LOOM_TRACKER_FEED_WRITER_PASSWORD)"
            ),
        )
        command.set_defaults(func=_command)
        if name == "init":
            command.add_argument("--host", required=True, help="ClickHouse host of the record")
            command.add_argument(
                "--port",
                type=int,
                default=8443,
                help="ClickHouse port of the record (default 8443)",
            )
            command.add_argument(
                "--database", required=True, help="Dedicated database of the record"
            )
            command.add_argument(
                "--insecure", action="store_true", help="Use HTTP for a private development record"
            )
        elif name == "documents":
            command.add_argument("--source", required=True, help="Name of the tracker source")
            command.add_argument(
                "--repo",
                help=(
                    "One repository in the source's allowlist; without it, every configured "
                    "repository of the source"
                ),
            )
            command.add_argument(
                "--rebuild",
                action="store_true",
                help=(
                    "Compose every document again from the stored rows, 500 issues at a "
                    "time; a cut run resumes from its cursor"
                ),
            )
        elif name == "ignore":
            command.add_argument("--source", required=True, help="Name of the tracker source")
            lists = {
                "--label": "Ignore issues that carry this label; repeat for more",
                "--login": "Ignore issues opened by this login and its comments; repeat for more",
                "--comment-login": (
                    "Ignore comments by this login and keep the issues it opened; repeat for more"
                ),
                "--remove-label": "Take this label off the list; repeat for more",
                "--remove-login": "Take this login off the list; repeat for more",
                "--remove-comment-login": "Take this login off the comment list; repeat for more",
            }
            for flag, text in lists.items():
                command.add_argument(flag, action="append", default=[], help=text)
        else:
            command.add_argument("--source", required=True, help="Name of the tracker source")
            command.add_argument(
                "--repo",
                required=True,
                help="A repository in the source's allowlist: owner/name, or workspace/TEAM",
            )
            _application_arguments(command)
        if name == "configure":
            command.add_argument(
                "--provider",
                choices=sorted(_TOKEN_ENV),
                default="github",
                help="Where the repository's issues come from; sync reads it from the record",
            )
            command.add_argument(
                "--token-env",
                help="Credential variable; default by provider: "
                + ", ".join(f"{provider}: {env}" for provider, env in sorted(_TOKEN_ENV.items())),
            )
            command.add_argument(
                "--read-only-token",
                action="store_true",
                help=(
                    "Attest the token or API key has only read permissions; "
                    "an application key's token is checked instead"
                ),
            )
            command.add_argument(
                "--max-pages", type=int, default=5, help="Pages per stream, from 2 to 100"
            )
