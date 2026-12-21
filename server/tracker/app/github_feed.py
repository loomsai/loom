"""An operator's bounded import into a separately owned tracker record."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from server.clients import github_feed as provider
from server.core.lease_writes import fenced
from server.core.repo_base import _CHClient
from server.core.secrets_at_rest import resealed, seal, unseal
from server.memory.app.provenance import writer_actor
from server.tracker.app import linear_feed
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed as linear_domain
from server.tracker.store import github_feed as store

VISIBILITY_TTL_S = 900  # not a setting: fixed freshness ceiling for stored access observations
TURN_TIMEOUT_S = 120  # not a setting: execution ceiling for one operator CLI turn
# Version 2 adds feed_providers; a version-1 record holds only GitHub repositories.
# Version 3 allows a repository with no sealed token, which an application key syncs.
# Version 4 adds feed_documents and the documents view.
# Version 5 adds feed_filters, the ignore lists the composer applies.
# Version 6 adds comment ignore lists and the shared composer's documents.
# Version 7 adds `upstream_id` to the item tables, and the item views derive ids from it.
SCHEMA_VERSION = 7
_DOCUMENTS_VERSION = 4
_FILTERS_VERSION = 5
_COMMENT_FILTERS_VERSION = 6
_UPSTREAM_ID_VERSION = 7
# not a setting: the issues one read and one insert compose; the rebuild cursor moves by it.
DOCUMENT_BATCH = 500
# not a setting: the repository rows one read of a list change takes.
REPOSITORY_BATCH = 500
_GITHUB_ACTOR = "process:tracker-github-feed"


@dataclass(frozen=True)
class _Observation:
    repository_id: int
    private: bool
    observed: datetime
    context: str  # what the provider's scans need from the check, such as a team id


@dataclass(frozen=True)
class _Provider:
    name: str
    purpose: str
    actor: str
    streams: tuple[str, ...]
    # A provider whose rows are always private may not be listed in a standard namespace.
    restricted_only: bool
    validate: Callable[[str], str]
    # (repository id, private, context) from one visibility check.
    observe: Callable[[str, str], Awaitable[tuple[int, bool, str]]]
    fetch: Callable[[dict[str, Any], str, Any, str, str], Awaitable[domain.Scan]]
    # A token for one repository from an application key; None where the provider has none.
    mint: Callable[[provider.Application, str], Awaitable[str]] | None = None


@dataclass
class _Access:
    """One run's token, in memory only."""

    token: str = field(repr=False)
    # Mints the run's one further token; None for a sealed token and once it is spent.
    renew: Callable[[], Awaitable[str]] | None = None


def _restricts(current: dict[str, Any], proof: _Observation | None) -> bool:
    return proof is not None and (
        current["repository_id"] != proof.repository_id
        or proof.private
        and not current["is_private"]
    )


async def _invalidate(
    ch: _CHClient, current: dict[str, Any], uncertain: Callable[[bool], None], purpose: str
) -> None:
    uncertain(True)
    await _put(ch, current | {"available": 0, "visible_until": domain.EPOCH}, purpose)
    uncertain(False)


async def _observe(ch: _CHClient, spec: _Provider, repo: str, token: str) -> _Observation:
    observed = await store.clock(ch)
    ident, private, context = await spec.observe(repo, token)
    return _Observation(ident, private, observed, context)


def _replayed(cursors: str) -> str:
    """The cursors of a repository first observed public: every stream starts again, and
    a rebuild cursor stays, so a list change that waits for its rebuild still gets it."""
    kept = json.loads(cursors)
    return json.dumps({"documents": kept["documents"]} if "documents" in kept else {})


def identity(org: str, actor: str = _GITHUB_ACTOR) -> dict[str, str]:
    if not org or org == "-":
        raise domain.FeedInputError("feed requires an explicit organization")
    return dict(
        org=org,
        namespace="-",
        agent="-",
        user_id="-",
        session_id="-",
        actor=writer_actor(actor),
        source_class="imported",
    )


def _key(database_uuid: str) -> str:
    return f"tracker-feed.writer/{database_uuid}"


async def require_owner(ch: _CHClient, org: str, owner_uuid: str) -> int:
    """The record's schema version, once the record is this deployment's."""
    row = await store.owner(ch)
    if (
        not row
        or row["org"] != org
        or str(row["owner_uuid"]) != owner_uuid
        # Every version `initialize` upgrades; a record ahead of this build is refused.
        or row["schema_version"] not in range(1, SCHEMA_VERSION + 1)
    ):
        raise domain.FeedInputError("record belongs to another deployment or schema")
    return int(row["schema_version"])


def _owner_row(org: str, owner_uuid: str) -> dict[str, Any]:
    return identity(org) | dict(owner_uuid=uuid.UUID(owner_uuid), schema_version=SCHEMA_VERSION)


async def initialize(ch: _CHClient, org: str, owner_uuid: str) -> None:
    target = await store.database_uuid(ch)
    if target == owner_uuid:
        raise domain.FeedInputError("record database must differ from the deployment database")
    async with fenced(_key(target)) as uncertain:
        found = {row["name"] for row in await store.objects(ch)}
        if found:
            if "feed_owner" not in found or found - set(store.TABLES + store.VIEWS):
                raise domain.FeedInputError("feed initialization requires an empty database")
        # The CREATE's comment claims ownership atomically across deployments;
        # an interrupted first insert remains resumable by that owner alone.
        tag = store.owner_tag(org, owner_uuid)
        uncertain(True)
        await store.claim_owner(ch, org, owner_uuid)
        if await store.owner_marker(ch) != tag:
            raise domain.FeedInputError("record belongs to another deployment or organization")
        if await store.owner(ch) is None:
            await ch.insert("feed_owner", [_owner_row(org, owner_uuid)])
        version = await require_owner(ch, org, owner_uuid)
        uncertain(False)
        for statement in store.statements()[1:]:
            uncertain(True)
            await ch.execute(statement)
            uncertain(False)
        if version != SCHEMA_VERSION:
            # An older record gains every table before the marker that requires them; an
            # older CLI refuses the record from then on.
            uncertain(True)
            if version < _COMMENT_FILTERS_VERSION:
                # The next sync of each repository composes its documents again, with
                # the head lines, the Markdown hygiene and the repository tag.
                await _restart_rebuilds(ch, org)
            await ch.insert("feed_owner", [_owner_row(org, owner_uuid)])
            uncertain(False)
            # The row's version is the record server's clock; after a rollback the older
            # row would still win, and Linear would refuse with no visible cause.
            if await require_owner(ch, org, owner_uuid) != SCHEMA_VERSION:
                raise domain.FeedInputError("record upgrade did not take; check its server clock")


def _metadata(repo: str, data: dict[str, Any]) -> tuple[int, bool]:
    name = data.get("full_name")
    ident = data.get("id")
    private = data.get("private")
    if not isinstance(name, str) or name.lower() != repo.lower() or not isinstance(private, bool):
        raise domain.FeedInputError("repository identity or visibility is unverifiable")
    return domain.positive_id(ident), private


async def _github_observe(repo: str, token: str) -> tuple[int, bool, str]:
    ident, private = _metadata(repo, await provider.metadata(repo, token))
    return ident, private, ""


async def _put(ch: _CHClient, row: dict[str, Any], purpose: str) -> None:
    rotated = resealed(purpose, row["token_enc"])
    if rotated is not None:
        row = row | {"token_enc": rotated}
    await store.put_repository(ch, row | {"revision": uuid.uuid4()})


async def _stored_provider(
    ch: _CHClient, org: str, repo: str, version: int, configured: bool
) -> str | None:
    # A repository configured without a marker predates feed_providers: GitHub.
    marker = await store.provider(ch, org, repo) if version >= 2 else None
    return marker or ("github" if configured else None)


async def feed_provider(ch: _CHClient, *, org: str, owner_uuid: str, repo: str) -> str:
    """The provider the repository is configured for, as a feed report names it: a key
    of `_PROVIDERS`, or "" for a repository not configured. The marker is a row of the
    team's own database, so a value that names no provider is not copied."""
    version = await require_owner(ch, org, owner_uuid)
    configured = bool(await store.repository(ch, org, repo))
    name = await _stored_provider(ch, org, repo, version, configured) or ""
    return name if name in _PROVIDERS else ""


async def _refuse_other_provider(
    ch: _CHClient, org: str, repo: str, version: int, configured: bool, spec: _Provider
) -> None:
    if await _stored_provider(ch, org, repo, version, configured) not in (None, spec.name):
        raise domain.FeedInputError("repository is configured for another provider")


async def configure(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    repo: str,
    token: str,
    allowed_repos: set[str],
    provider_name: str,
    open_repos: set[str],
    max_pages: int = 5,
    application: provider.Application | None = None,
) -> None:
    spec = _PROVIDERS.get(provider_name)
    if spec is None:
        raise domain.FeedInputError("unknown feed provider")
    mint = _minter(spec, application)
    repo = spec.validate(repo)
    registered = {name for name in allowed_repos if name.lower() == repo.lower()}
    if not registered:
        raise domain.FeedInputError("repository is outside the registered source allowlist")
    if len(registered) > 1:
        raise domain.FeedInputError("source allowlist must use one spelling per repository")
    repo = registered.pop()
    if spec.restricted_only and repo.lower() in {name.lower() for name in open_repos}:
        raise domain.FeedInputError("this provider's repositories need restricted namespaces")
    if not (token or mint) or not 2 <= max_pages <= 100:
        raise domain.FeedInputError(
            "a read-only token or an application key, and 2..100 max-pages, are required"
        )
    version = await require_owner(ch, org, owner_uuid)
    if version < 2 and spec.name != "github":
        raise domain.FeedInputError("record predates provider markers; rerun init")
    if mint and version < 3:
        # A build that reads only version 2 takes a row with no sealed token for a
        # revoked one and hides it.
        raise domain.FeedInputError("record predates application keys; rerun init")
    target = await store.database_uuid(ch)
    snapshot = await store.repository(ch, org, repo)
    await _refuse_other_provider(ch, org, repo, version, snapshot is not None, spec)
    if mint:
        # Nothing was read yet: a refused mint hides nothing.
        token = await mint(repo)
    try:
        proof = await _observe(ch, spec, repo, token)
    except (provider.FeedProviderError, domain.FeedInputError):
        if snapshot:
            await _hide(ch, snapshot, target, owner_uuid, spec.purpose)
        raise
    async with fenced(_key(target)) as uncertain:
        version = await require_owner(ch, org, owner_uuid)
        existing = await store.repository(ch, org, repo)
        # Another provider's repository, configured meanwhile, is refused untouched.
        await _refuse_other_provider(ch, org, repo, version, existing is not None, spec)
        if existing and existing["repository_id"] != proof.repository_id:
            await _invalidate(ch, existing, uncertain, spec.purpose)
            raise domain.FeedInputError("repository identity changed; use a separate record")
        if (existing is None) != (snapshot is None) or (
            existing and snapshot and str(existing["revision"]) != str(snapshot["revision"])
        ):
            if existing and _restricts(existing, proof):
                await _invalidate(ch, existing, uncertain, spec.purpose)
            raise domain.FeedInputError("feed changed while configuring; retry the turn")
        row = identity(org, spec.actor) | dict(
            repository=repo,
            repository_id=proof.repository_id,
            owner_uuid=uuid.UUID(owner_uuid),
            token_enc="" if mint else seal(spec.purpose, token),
            is_private=int(proof.private),
            available=1,
            visible_until=proof.observed + timedelta(seconds=VISIBILITY_TTL_S),
            cursors="{}"
            if not existing
            else existing["cursors"]
            if proof.private or not existing["is_private"]
            else _replayed(existing["cursors"]),
            max_pages=max_pages,
        )
        uncertain(True)
        if version >= 2:
            # The marker lands before the configuration that sync reads it for.
            await store.put_provider(
                ch, identity(org, spec.actor) | dict(repository=repo, provider=spec.name)
            )
        await _put(ch, row, spec.purpose)
        uncertain(False)


async def _hide(
    ch: _CHClient,
    row: dict[str, Any],
    target: str,
    owner_uuid: str,
    purpose: str,
    *,
    proof: _Observation | None = None,
) -> None:
    async with fenced(_key(target)) as uncertain:
        await require_owner(ch, row["org"], owner_uuid)
        current = await store.repository(ch, row["org"], row["repository"])
        if not current:
            return
        if str(current["revision"]) == str(row["revision"]) or _restricts(current, proof):
            await _invalidate(ch, current, uncertain, purpose)


async def _github_fetch(
    row: dict[str, Any], stream: str, state: Any, token: str, context: str
) -> domain.Scan:
    since = domain.timestamp(state) if state is not None else None
    repo = row["repository"]
    batch = await provider.pages(repo, token, stream, since, max_pages=row["max_pages"])
    records: dict[str, list[dict[str, Any]]] = {}
    for item in batch.items:
        if stream == "items":
            is_pr = "pull_request" in item
            data = (
                await provider.pull_request(repo, token, domain.positive_id(item.get("number")))
                if is_pr
                else item
            )
            record = domain.item_row(repo, data, is_pr=is_pr)
            table = "feed_prs" if is_pr else "feed_issues"
        else:
            record = domain.comment_row(repo, item, review=stream == "review_comments")
            table = "feed_comments"
        records.setdefault(table, []).append(record)
    cursor = domain.next_cursor(batch.items, complete=batch.complete, previous=since)
    return domain.Scan(
        len(batch.items), records, [], cursor.isoformat() if cursor is not None else None
    )


_PROVIDERS = {
    "github": _Provider(
        name="github",
        purpose=domain.SECRET_PURPOSE,
        actor=_GITHUB_ACTOR,
        streams=tuple(provider.STREAMS),
        restricted_only=False,
        validate=domain.repository,
        observe=_github_observe,
        fetch=_github_fetch,
        mint=provider.installation_token,
    ),
    "linear": _Provider(
        name="linear",
        purpose=linear_domain.SECRET_PURPOSE,
        actor="process:tracker-linear-feed",
        streams=linear_feed.STREAMS,
        restricted_only=True,
        validate=linear_domain.repository,
        observe=linear_feed.observe,
        fetch=linear_feed.fetch,
    ),
}


async def _ignored(ch: _CHClient, org: str, version: int) -> domain.Filters:
    """The ignore lists as they are now, read under the record writer's lease; a record
    that predates them has none. Only a record of `_COMMENT_FILTERS_VERSION` or later
    holds a comment login, since `ignore` refuses one on an older record."""
    if version < _FILTERS_VERSION:
        return domain.Filters()
    listed = await store.filters(ch, org)
    return domain.Filters(
        labels=frozenset(row["value"] for row in listed if row["kind"] == "label"),
        logins=frozenset(row["value"] for row in listed if row["kind"] == "login"),
        comment_logins=frozenset(row["value"] for row in listed if row["kind"] == "comment_login"),
    )


async def _compose(
    ch: _CHClient,
    spec: _Provider,
    row: dict[str, Any],
    numbers: list[int],
    *,
    private: bool,
    observed: datetime,
    ignored: domain.Filters,
    keep_private: bool = False,
) -> None:
    """Write the documents of the issues among `numbers` again from the stored rows, under
    the record writer's lease. A number that names a pull request writes nothing. With
    `keep_private`, the caller observed none of these issues: a document stored private
    is written private again, whatever its stored rows carry. Which documents are stored
    private is read only when `private` does not already write every row private."""
    numbers = sorted(set(numbers))
    for start in range(0, len(numbers), DOCUMENT_BATCH):
        issues, comments = await store.document_sources(
            ch, row["org"], row["repository"], numbers[start : start + DOCUMENT_BATCH]
        )
        by_issue: dict[int, list[dict[str, Any]]] = {}
        for comment in comments:
            by_issue.setdefault(comment["item_number"], []).append(comment)
        held = (
            await store.private_documents(
                ch, row["org"], row["repository"], [int(issue["number"]) for issue in issues]
            )
            if keep_private and not private
            else set()
        )
        rows = [
            domain.document_row(
                issue,
                by_issue.get(issue["number"], []),
                repo=row["repository"],
                container_label="Team" if spec.name == "linear" else "Repository",
                private=private or int(issue["number"]) in held,
                observed=observed,
                ignored=ignored,
            )
            for issue in issues
        ]
        await store.put_documents(ch, rows, identity(row["org"], spec.actor), row["repository"])


async def _publish(
    ch: _CHClient,
    spec: _Provider,
    row: dict[str, Any],
    owner_uuid: str,
    target: str,
    stream: str,
    scan: domain.Scan,
    proof: _Observation,
) -> bool:
    """Publish one stream's records and then its cursor; a None cursor keeps the stored one."""
    cursor = scan.cursor
    async with fenced(_key(target)) as uncertain:
        version = await require_owner(ch, row["org"], owner_uuid)
        current = await store.repository(ch, row["org"], row["repository"])
        if not current:
            return False
        if str(current["revision"]) != str(row["revision"]):
            if _restricts(current, proof):
                await _invalidate(ch, current, uncertain, spec.purpose)
            return False
        # A retracted item's stored comments are rewritten without text in bounded parts:
        # with more left, the cursor stays and the next turn repeats the scan, which skips
        # the comments already rewritten.
        stored, more = await store.item_comments(ch, row["org"], row["repository"], scan.retracted)
        if more:
            cursor = None
        # Reset before the first public write so an interrupted replay resumes.
        if current["is_private"] and not proof.private:
            current["cursors"] = _replayed(current["cursors"])
        current |= dict(
            is_private=int(proof.private),
            available=1,
            visible_until=proof.observed + timedelta(seconds=VISIBILITY_TTL_S),
        )
        uncertain(True)
        await _put(ch, current, spec.purpose)
        tables = dict(scan.records)
        if stored:
            blank = [comment | {"body": "", "author": ""} for comment in stored]
            tables["feed_comments"] = [*tables.get("feed_comments", []), *blank]
        for table, items in tables.items():
            # Readers can learn this table's part before repository metadata.
            stamped = [item | {"is_private": int(proof.private)} for item in items]
            if version < _UPSTREAM_ID_VERSION:
                # An older record's item tables have no `upstream_id` until `init` adds it,
                # and its views derive ids from `source_id` until then.
                for item in stamped:
                    item.pop("upstream_id", None)
            await store.put_items(
                ch, table, stamped, identity(row["org"], spec.actor), row["repository"]
            )
        if version >= _DOCUMENTS_VERSION:
            if proof.private:
                # Every private turn, so one cut after the repository row is finished by
                # the next; with no public document left it reads their keys, no body, and
                # writes nothing.
                await store.mark_documents_private(
                    ch, row["org"], row["repository"], proof.observed
                )
            # The issues this turn wrote and the issues whose comments it wrote, before
            # the cursor: a cut turn replays them.
            changed = [item["number"] for item in tables.get("feed_issues", [])]
            changed += [
                item["item_number"]
                for item in tables.get("feed_comments", [])
                if not item["review"]
            ]
            await _compose(
                ch,
                spec,
                row,
                changed,
                private=proof.private,
                observed=proof.observed,
                ignored=await _ignored(ch, row["org"], version),
            )
        cursors = json.loads(current["cursors"])
        if cursor is not None:
            cursors[stream] = cursor
        await _put(ch, current | {"cursors": json.dumps(cursors, sort_keys=True)}, spec.purpose)
        uncertain(False)
        return True


def _minter(
    spec: _Provider, application: provider.Application | None
) -> Callable[[str], Awaitable[str]] | None:
    """What mints the application's token for a repository; None without an application."""
    if application is None:
        return None
    if spec.mint is None:
        raise domain.FeedInputError("an application key reads GitHub repositories only")
    return partial(spec.mint, application)


async def _scan(
    ch: _CHClient,
    spec: _Provider,
    row: dict[str, Any],
    stream: str,
    access: _Access,
    target: str,
    owner_uuid: str,
) -> tuple[_Observation, domain.Scan]:
    """Observe the repository, then scan one stream from its stored cursor."""
    proof = None
    try:
        while True:
            state = json.loads(row["cursors"]).get(stream)
            try:
                # The stored spelling is the allowlist's, the one configure checked.
                proof = await _observe(ch, spec, row["repository"], access.token)
                if proof.repository_id != row["repository_id"]:
                    raise domain.FeedInputError("repository identity changed")
                if row["is_private"] and not proof.private:
                    state = None
                scan = await spec.fetch(row, stream, state, access.token, proof.context)
                return proof, scan
            except provider.FeedTokenRefused:
                if access.renew is None:
                    raise
                # `proof` is kept: the second observation replaces it before any publish, and it
                # still counts for hiding when the mint or the second observation fails.
                renew, access.renew = access.renew, None
                access.token = await renew()
    except (Exception, asyncio.CancelledError):  # rejected scans invalidate visibility
        await _hide(ch, row, target, owner_uuid, spec.purpose, proof=proof)
        raise


async def sync(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    repo: str,
    allowed_repos: set[str],
    application: provider.Application | None = None,
    say: Callable[[str], None] | None = None,
) -> dict[str, int]:
    if repo.lower() not in {name.lower() for name in allowed_repos}:
        raise domain.FeedInputError("repository is outside the registered source allowlist")
    await require_owner(ch, org, owner_uuid)
    # The row, then the version again: configure writes the marker before the row and a
    # version only rises, so a first configure landing now is not read as GitHub.
    first = await store.repository(ch, org, repo)
    if not first:
        raise domain.FeedInputError("repository feed is not configured")
    version = await require_owner(ch, org, owner_uuid)
    spec = _PROVIDERS.get(await _stored_provider(ch, org, repo, version, True) or "")
    if spec is None:
        raise domain.FeedInputError("repository names an unknown feed provider")
    mint = _minter(spec, application)
    repo = spec.validate(repo)
    target = await store.database_uuid(ch)
    counts: dict[str, int] = {}
    deadline = time.monotonic() + TURN_TIMEOUT_S
    async with asyncio.timeout(TURN_TIMEOUT_S):
        access = _Access("")
        if mint:
            if first["token_enc"] and say:
                say("application key in use: the repository's sealed token is not read")
            # Nothing was read yet: a refused mint hides nothing.
            renew = partial(mint, first["repository"])
            access = _Access(await renew(), renew)
        for stream in spec.streams:
            row = await store.repository(ch, org, repo)
            if not row:
                raise domain.FeedInputError("repository feed is not configured")
            if not mint:
                if not row["token_enc"]:
                    # Configured for an application key: nothing was revoked or hidden.
                    raise domain.FeedInputError(
                        "repository has no sealed token; sync it with the application key"
                    )
                access = _Access(unseal(spec.purpose, row["token_enc"]))
                if not access.token:
                    await _hide(ch, row, target, owner_uuid, spec.purpose)
                    raise domain.FeedInputError("feed credential cannot be opened")
            proof, scan = await _scan(ch, spec, row, stream, access, target, owner_uuid)
            published = await _publish(
                ch,
                spec,
                row,
                owner_uuid,
                target,
                stream,
                scan,
                proof,
            )
            if not published:
                raise domain.FeedInputError("feed changed while fetching; retry the turn")
            counts[stream] = scan.rows_read
    # A rebuild that a list change asked for, or that a cut `documents --rebuild` left,
    # goes on in the rest of the turn's time; the next turn takes what is left.
    row = await store.repository(ch, org, repo)
    if row and "documents" in json.loads(row["cursors"]):
        await _rebuild(ch, spec, org, row["repository"], owner_uuid, target, resume_until=deadline)
    return counts


async def _rebuild(
    ch: _CHClient,
    spec: _Provider,
    org: str,
    repo: str,
    owner_uuid: str,
    target: str,
    *,
    resume_until: float | None = None,
) -> None:
    """Compose every document of the repository again from its stored rows, one batch
    under each lease. The cursor follows each batch, so a cut run resumes after the last
    batch it wrote; it leaves the row with the last batch. The row keeps its revision:
    a rebuild changes no credential, visibility or stream cursor, so a turn that fetched
    before a batch still publishes after it, and that publication keeps the cursor
    because it writes the row it reads under the lease. Each batch reads the cursor and
    the ignore lists under its lease, and a list change sets the cursor to the first
    issue under that lease, so the run goes back over every row it composed before the
    change. A batch observes nothing, so it publishes nothing: a document stored private
    stays private. With `resume_until`, a time of the monotonic clock, only a rebuild
    that has a cursor goes on, and no batch starts at or after that time."""
    last = False
    while not last:
        if resume_until is not None and time.monotonic() >= resume_until:
            return
        async with fenced(_key(target)) as uncertain:
            version = await require_owner(ch, org, owner_uuid)
            current = await store.repository(ch, org, repo)
            if not current:
                raise domain.FeedInputError("repository feed is not configured")
            cursors = json.loads(current["cursors"])
            if resume_until is not None and "documents" not in cursors:
                return
            numbers = await store.issue_numbers(
                ch, org, repo, int(cursors.get("documents") or 0), DOCUMENT_BATCH
            )
            if not numbers and "documents" not in cursors:
                return
            ignored = await _ignored(ch, org, version)
            # No request is made: the privacy and its time are the stored observation's.
            observed = max(
                domain.EPOCH,
                domain.utc(current["visible_until"]) - timedelta(seconds=VISIBILITY_TTL_S),
            )
            uncertain(True)
            await _compose(
                ch,
                spec,
                current,
                numbers,
                private=bool(current["is_private"]),
                observed=observed,
                ignored=ignored,
                keep_private=True,
            )
            last = len(numbers) < DOCUMENT_BATCH
            if last:
                cursors.pop("documents", None)
            else:
                cursors["documents"] = numbers[-1]
            await store.put_repository(
                ch, current | {"cursors": json.dumps(cursors, sort_keys=True)}
            )
            uncertain(False)


async def documents(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    repo: str | None,
    allowed_repos: set[str],
    rebuild: bool = False,
) -> dict[str, Any]:
    """The document count and the rebuild cursor of `repo`, or of every configured
    repository of the allowlist, with the record's schema version; `rebuild` composes
    their documents again first."""
    if repo is not None and repo.lower() not in {name.lower() for name in allowed_repos}:
        raise domain.FeedInputError("repository is outside the registered source allowlist")
    version = await require_owner(ch, org, owner_uuid)
    if version < _DOCUMENTS_VERSION:
        raise domain.FeedInputError("record predates issue documents; rerun init")
    target = await store.database_uuid(ch)
    report: dict[str, dict[str, Any]] = {}
    for name in [repo] if repo is not None else sorted(allowed_repos):
        row = await store.repository(ch, org, name)
        if not row:
            continue
        name = row["repository"]
        if rebuild:
            spec = _PROVIDERS.get(await _stored_provider(ch, org, name, version, True) or "")
            if spec is None:
                raise domain.FeedInputError("repository names an unknown feed provider")
            await _rebuild(ch, spec, org, name, owner_uuid, target)
            row = await store.repository(ch, org, name) or row
        report[name] = dict(
            documents=await store.document_count(ch, org, name),
            rebuild_cursor=json.loads(row["cursors"]).get("documents"),
        )
    if repo is not None and not report:
        raise domain.FeedInputError("repository feed is not configured")
    return {"repositories": report, "schema_version": version}


async def _restart_rebuilds(ch: _CHClient, org: str) -> None:
    """Set the rebuild cursor of every repository of the record to the first issue, under
    the record writer's lease. Each row keeps its revision, as a rebuild batch keeps it."""
    after = ""
    while True:
        rows = await store.repositories(ch, org, after, REPOSITORY_BATCH)
        for current in rows:
            cursors = json.loads(current["cursors"]) | {"documents": 0}
            await store.put_repository(
                ch, current | {"cursors": json.dumps(cursors, sort_keys=True)}
            )
        if len(rows) < REPOSITORY_BATCH:
            return
        after = rows[-1]["repository"]


async def ignore(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    add: dict[str, list[str]],
    remove: dict[str, list[str]],
) -> dict[str, Any]:
    """Put labels, logins and comment logins on the record's ignore lists or take them
    off, then report the lists: each label and login with the number of stored issues it
    hides from the documents, and each comment login with the number of stored issue
    comments it hides. A change sets every repository's rebuild cursor to the first
    issue, so the next `sync` of a repository, or `documents --rebuild`, composes its
    documents again."""
    changes = domain.filter_changes(add, remove)
    version = await require_owner(ch, org, owner_uuid)
    if version < _FILTERS_VERSION:
        raise domain.FeedInputError("record predates ignore lists; rerun init")
    if version < _COMMENT_FILTERS_VERSION and any(k == "comment_login" for k, _ in changes):
        raise domain.FeedInputError("record predates comment ignore lists; rerun init")
    if changes:
        async with fenced(_key(await store.database_uuid(ch))) as uncertain:
            await require_owner(ch, org, owner_uuid)
            listed = {(row["kind"], row["value"]) for row in await store.filters(ch, org)}
            # A value already on its list, or already off it, is no change.
            added = [key for key, deleted in changes.items() if not deleted and key not in listed]
            removed = [key for key, deleted in changes.items() if deleted and key in listed]
            if len(listed) + len(added) - len(removed) > store.MAX_FILTERS:
                raise domain.FeedInputError(
                    f"the ignore lists hold at most {store.MAX_FILTERS} values"
                )
            rows = [
                identity(org) | dict(kind=kind, value=value, deleted=deleted)
                for deleted, keys in ((0, added), (1, removed))
                for kind, value in keys
            ]
            if rows:
                uncertain(True)
                # The cursors first: a run cut between the two writes leaves the lists
                # as they were, so its repeat is a change again and sets every cursor.
                await _restart_rebuilds(ch, org)
                await store.put_filters(ch, rows)
                uncertain(False)
    ignored = await _ignored(ch, org, version)
    labels, logins = await store.hidden_counts(
        ch, org, sorted(ignored.labels), sorted(ignored.logins)
    )
    comments = await store.hidden_comment_counts(ch, org, sorted(ignored.comment_logins))
    return {
        "labels": {v: {"documents_hidden": labels.get(v, 0)} for v in sorted(ignored.labels)},
        "logins": {v: {"documents_hidden": logins.get(v, 0)} for v in sorted(ignored.logins)},
        "comment_logins": {
            v: {"comments_hidden": comments.get(v, 0)} for v in sorted(ignored.comment_logins)
        },
        "schema_version": version,
    }
