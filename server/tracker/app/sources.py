"""tracker.source.* — the tracker sources an org has, read for the dashboard and the
CLI.

`tracker.source.list` is org-level (no namespace to gate on): any signed-in
principal of an org sees every tracker source the org has, its contract verdict,
its breaker, and the tracker namespaces reading it — each with the directory
row's effective join rule and the caller's own standing there, so a card can
offer Join / Request / Open without another call. Secrets are never on the
wire: a source is named by host and database, never by user or password.

A source is named on the wire by the name its org knows it by, and keyed inside by
its deployment-unique key (`sources.key_for`). Another org's source answers as an
unknown name does, so an answer never confirms that a name exists elsewhere.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from server.auth import authz
from server.auth.context import current_auth, current_caller
from server.auth.grant_claims import accounts_change, to_its_end_within_claims
from server.auth.single_user import acting_subject
from server.core import governance_journal, pg, pg_registry
from server.core.datetimes import utc_now
from server.core.errors import (
    AuthInsufficientError,
    LegalHoldError,
    ValidationError,
    caller_text,
)
from server.core.listed_names import quoted_name
from server.identity.api.models import NamespaceDeleteInput
from server.identity.app import namespace as namespace_ops
from server.observability import degradations
from server.observability.metrics import record_tracker_edges_dropped
from server.operations.base import Role, rank_role
from server.settings import settings
from server.tracker.api.models import (
    AudienceCheck,
    CurrentRuleView,
    DanglingEdges,
    TemplateReadiness,
    TrackerContractInput,
    TrackerContractOutput,
    TrackerSourceAddInput,
    TrackerSourceAddOutput,
    TrackerSourceCheckInput,
    TrackerSourceCheckOutput,
    TrackerSourceInspectInput,
    TrackerSourceInspectOutput,
    TrackerSourceListInput,
    TrackerSourceListOutput,
    TrackerSourceRemoveInput,
    TrackerSourceRemoveOutput,
    TrackerSourceRotateInput,
    TrackerSourceRotateOutput,
    TrackerSourceSetAudienceInput,
    TrackerSourceSetAudienceOutput,
    TrackerSourceSetMappingInput,
    TrackerSourceSetMappingOutput,
)
from server.tracker.app import contract
from server.tracker.domain import catalogue, feature_sample
from server.tracker.domain import contract as record_contract
from server.tracker.domain.current import CURRENT, VERSION_RULE, rule_text
from server.tracker.domain.scope import (
    RESTRICTED_ONLY,
    Audience,
    Reach,
    reach,
    restricted_repo,
    settings_held,
)
from server.tracker.domain.sources import SOURCE_NAME_RE, DbSource, NamespaceEntry
from server.tracker.store.source import contract_reports, source_health

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.grant_cache import GrantMap

logger = logging.getLogger(__name__)


def _require_same_org(org: str) -> None:
    from server.auth.authz import may_act_in_org
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        raise AuthInsufficientError(f"principal cannot act in org {quoted_name(org)}")


def _key(org: str, name: str) -> str:
    """The key of the source `org` knows as `name`; an unknown name, and another org's
    source of the name, are refused alike."""
    from server.tracker.domain import sources

    key = sources.key_for(org, name)
    if key is None:
        raise ValidationError(f"{name!r} is not a registered tracker source", code="NOT_A_SOURCE")
    return key


def _contract_shown(report: record_contract.ContractReport, name: str) -> dict[str, Any]:
    """A report as an answer shows it: under the source's name, never its key."""
    return {**report.to_dict(), "source": name}


# The directory columns a tracker namespace's listing reads.
_DIRECTORY_COLUMNS = (
    "namespace",
    "visibility",
    "join_policy",
    "requires_approval",
    "classification",
    "kind",
    "active",
)


async def _directory_rows(org: str, names: list[str]) -> dict[str, dict[str, Any]]:
    """The loom.namespaces rows of the tracker namespaces, by name (under the Postgres
    authority, the registry head's)."""
    if not names:
        return {}
    from server.core.ch import get_client

    if pg.enabled():
        rows = await pg_registry.select(
            _DIRECTORY_COLUMNS, "org = $1 AND namespace = ANY($2::text[])", org, names
        )
    else:
        rows = await get_client().query_all(
            """
            SELECT namespace, toString(visibility) AS visibility,
                   toString(join_policy) AS join_policy,
                   requires_approval, toString(classification) AS classification,
                   toString(kind) AS kind, active
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace IN {names:Array(String)}
            """,
            params={"org": org, "names": names},
        )
    return {str(r.get("namespace") or ""): dict(r) for r in rows}


async def _caller_grants(org: str, subject: str, names: list[str]) -> dict[str, dict[str, str]]:
    """The caller's live grant per tracker namespace: {namespace: {role, pending_role}}."""
    if not subject or not names:
        return {}
    from server.auth.aliases import subject_aliases
    from server.core.ch import get_client

    subs = await subject_aliases(org, subject)
    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT namespace, role, status, coalesce(pending_role, '') AS pending_role"
            " FROM loom.namespace_grants WHERE org = $1 AND subject = ANY($2)"
            " AND namespace = ANY($3) AND revoked_at IS NULL",
            org,
            subs,
            names,
        )
    else:
        rows = await get_client().query_all(
            """
        SELECT namespace, toString(role) AS role, toString(status) AS status,
               toString(ifNull(pending_role, '')) AS pending_role
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND subject IN {subs:Array(String)}
          AND namespace IN {names:Array(String)} AND revoked_at IS NULL
        """,
            params={"org": org, "sub": subject, "subs": subs, "names": names},
        )
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        ns = str(r.get("namespace") or "")
        status = str(r.get("status") or "active")
        role = str(r.get("role") or "")
        pending = str(r.get("pending_role") or "")
        if status == "pending":
            out[ns] = {"role": "", "pending_role": pending or role}
        else:
            out[ns] = {"role": role, "pending_role": pending}
    return out


async def _creator_grants(org: str) -> GrantMap | None:
    """The live grants of the creator the caller reads through: a delegated token's
    `creator`, whose grant its gate checks (`authz._check_delegated`), else an inheriting
    service account's (`service_accounts.inheriting_creator`); None for any other caller or
    a failed read, which reads as no inheritance, as the gate's own does."""
    from server.auth.service_accounts import inheriting_creator
    from server.core import grant_cache

    auth = current_auth()
    if auth is None:
        return None
    try:
        creator = auth.creator or await inheriting_creator(org, auth.subject)
        return await grant_cache.grant_map(org, creator) if creator else None
    except Exception as e:  # noqa: BLE001 — the listing must not fail on the creator's grants
        degradations.partial("tracker", "inherited_roles_unread", e)
        return None


CONTRACT_SNAPSHOT_KEY = "qa_contract_snapshot"  # storage key
FRESHNESS_SNAPSHOT_KEY = "qa_freshness_snapshot"
FEED_STATE_KEY = "feed"  # storage key
# How a failed feed run ended. The row and the wire carry one of these, never an
# exception's text: a refusal can name a key file, a host or a repository.
FEED_ERROR_CODES: tuple[str, ...] = (
    "credential",
    "provider",
    "capacity",
    "refused",
    "timeout",
    "internal",
)


async def _published(
    org: str, ns: str, key: str, max_age_s: float | None = None
) -> dict[str, Any] | None:
    """A view another process published within
    `max_age_s`, from `code_index_state`; None for none, stale or unparsable."""
    if max_age_s is None:
        max_age_s = settings.tracker_snapshot_ttl_s
    import json
    from datetime import UTC, datetime

    from server.code.app.reads import code_index

    try:
        rows = await code_index().all_state(org, ns)
    except Exception as e:  # noqa: BLE001 — reads live instead
        logger.debug("tracker.source.list: published read failed: %s", e)
        return None
    row = rows.get(key) if isinstance(rows, dict) else None
    if not isinstance(row, dict) or not row.get("value"):
        return None
    at = row.get("updated_at")
    if not isinstance(at, datetime):
        return None
    at_utc = at if at.tzinfo else at.replace(tzinfo=UTC)
    if (datetime.now(UTC) - at_utc).total_seconds() > max_age_s:
        return None
    try:
        out = json.loads(str(row["value"]))
    except Exception:  # noqa: BLE001 — reads live instead
        return None
    return out if isinstance(out, dict) else None


async def _publish(org: str, ns: str, key: str, view: dict[str, Any]) -> None:
    import json

    from server.code.app.reads import code_index

    try:
        await code_index().set_state(
            org,
            ns,
            key,
            json.dumps(view, default=str),
            detail="tracker view shared across processes",
        )
    except Exception as e:  # noqa: BLE001 — a failed publish costs nothing but the next miss
        logger.debug("tracker.source.list: publish failed: %s", e)


def _source_ns(name: str) -> str:
    """The `code_index_state` namespace a source's org-level rows live under."""
    return f"tracker-source:{name}"


async def record_feed_run(org: str, name: str, *, provider: str, ok: bool, error: str = "") -> None:
    """Store how the source's last feed run ended: one row per source, replaced by the
    next run of any of its repositories. `error` is "" for a run that ended without one,
    else a code of `FEED_ERROR_CODES`. A failed write raises: the caller decides what an
    unreported run means."""
    import json

    from server.code.app.reads import code_index

    # The check keeps an exception's text out of the row whatever a caller passes.
    if error not in (("",) if ok else FEED_ERROR_CODES):
        raise ValueError("unknown feed error code")
    value = {
        "provider": provider,
        "last_run_at": utc_now().replace(microsecond=0).isoformat(),
        "ok": ok,
        "error": error,
    }
    await code_index().set_state(
        org,
        _source_ns(name),
        FEED_STATE_KEY,
        json.dumps(value),
        detail="the last tracker feed run",
    )


def _feed_view(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The stored feed report as a row serves it: its four keys, typed, and nothing else
    of the stored value. None when no run was reported: no row, an emptied one, or a
    value that is not a JSON object."""
    import json

    raw = str((entry or {}).get("value") or "")
    if not raw:
        return None
    try:
        stored = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(stored, dict):
        return None
    return {
        "provider": str(stored.get("provider") or ""),
        "last_run_at": str(stored.get("last_run_at") or ""),
        "ok": stored.get("ok") is True,
        "error": str(stored.get("error") or ""),
    }


async def _feed_views(org: str, names: list[str]) -> dict[str, dict[str, Any] | None] | None:
    """Each source's feed report, in one state read for the whole listing. None when the
    read failed: the rows then carry no `feed`, which says not known, where a `feed` of
    None says no run was reported."""
    from server.code.app.reads import code_index

    try:
        states = await code_index().all_state_many([(org, _source_ns(n)) for n in names])
    except Exception as e:  # noqa: BLE001 — the listing must not fail on the feed report
        degradations.partial("tracker", "feed_unread", e)
        return None
    return {n: _feed_view(states.get((org, _source_ns(n)), {}).get(FEED_STATE_KEY)) for n in names}


async def _forget_feed(org: str, name: str) -> None:
    """Empty a retired source's feed report with a newer empty row, which reads as no
    run reported; a later source of the same name starts without it."""
    from server.code.app.reads import code_index

    try:
        await code_index().set_state(org, _source_ns(name), FEED_STATE_KEY, "")
    except Exception as e:  # noqa: BLE001 — the source is retired either way
        logger.warning("tracker.source.remove: feed report of %s/%s not cleared: %s", org, name, e)


async def _contract_view(
    key: str, name: str, database: str, configured: bool, org: str = ""
) -> dict[str, Any]:
    """The cached contract verdict of the source keyed `key`, which `org` knows as
    `name`, else one bounded check; never raises."""

    rep = contract_reports.cached(key)
    if rep is None and configured and org:
        # A verdict another process reached within the minute — the check itself costs ~120 ms
        # of handler time, which a cold listing would otherwise pay on most dashboard calls.
        published = await _published(org, _source_ns(name), CONTRACT_SNAPSHOT_KEY)
        if published is not None:
            return published
    checked_here = False
    if rep is None and configured and contract.enforced():
        try:
            rep = await asyncio.wait_for(
                contract.check_shared(key, database),
                timeout=settings.tracker_contract_check_budget_s,
            )
            checked_here = rep is not None
        except Exception as e:  # noqa: BLE001 — the card says "unchecked", not a 500
            degradations.partial("tracker", "contract_unchecked", e)
            logger.info("tracker.source.list: contract check of %r did not answer: %s", key, e)
            rep = None
    if rep is None:
        return {
            "ok": None,
            "summary": "unchecked",
            "checked_at": "",
            "optional_present": [],
            "features": {},
            "readiness": None,
        }
    d = rep.to_dict()
    rows = template_readiness(rep)
    view = {
        "ok": d["ok"],
        "summary": d["summary"],
        "checked_at": _iso(rep.checked_at),
        "optional_present": d["optional_present"],
        "features": d["features"],
        # the card's templates row: how many are ready, and each one not provided
        "readiness": {
            "ready": sum(r.status == "ready" for r in rows),
            "not_provided": [
                {"template": r.template, "missing": r.not_provided}
                for r in rows
                if r.status == "not_provided"
            ],
        },
    }
    if checked_here and org:
        await _publish(org, _source_ns(name), CONTRACT_SNAPSHOT_KEY, view)
    return view


def template_readiness(rep: record_contract.ContractReport | None) -> list[TemplateReadiness]:
    """Each template's readiness on a source's report, with the setting inputs Loom's own
    configuration holds; `unchecked` without a report."""
    return [
        TemplateReadiness.model_validate(r)
        for r in catalogue.readiness(rep, settings_set=settings_held())
    ]


def _iso(monotonic_at: float) -> str:
    """A `time.monotonic()` stamp rendered as the wall-clock ISO instant it
    corresponds to ("" when never)."""
    import time
    from datetime import UTC, datetime

    if not monotonic_at:
        return ""
    wall = time.time() - (time.monotonic() - monotonic_at)
    return datetime.fromtimestamp(wall, UTC).replace(microsecond=0).isoformat()


def _breaker_view(key: str, configured: bool) -> dict[str, Any]:
    """The source's breaker; a source without a credential has nothing to
    break yet and says so."""
    from server.tracker.store.source import qa_intel

    if not configured:
        return {"state": "unconfigured", "consecutive_failures": 0}
    try:
        return dict(qa_intel.circuit_status(key))
    except Exception:  # noqa: BLE001 — no slot yet: nothing has failed
        return {"state": "CLOSED", "consecutive_failures": 0}


async def _freshness(org: str, namespace: str) -> dict[str, Any]:
    """Item counts and the newest update of the source, read through one
    standard namespace of it; {} when it cannot be read in time."""
    from server.tracker.app.source import tracker_source

    # The counts another process read within the
    # minute, before a bounded read of the source itself.
    published = await _published(org, namespace, FRESHNESS_SNAPSHOT_KEY)
    if published is not None:
        return published
    try:
        out = await asyncio.wait_for(
            tracker_source(org, namespace).item_counts(org, namespace),
            timeout=settings.tracker_freshness_budget_s,
        )
    except Exception as e:  # noqa: BLE001 — freshness is advisory
        degradations.partial("tracker", "freshness_unread", e)
        logger.info("tracker.source.list: freshness of %s/%s did not answer: %s", org, namespace, e)
        return {}
    if isinstance(out, dict) and out:
        await _publish(org, namespace, FRESHNESS_SNAPSHOT_KEY, out)
    return out


def _namespace_view(
    org: str,
    entry: Any,
    row: dict[str, Any] | None,
    grant: dict[str, str] | None,
    creator_grants: GrantMap | None,
) -> dict[str, Any]:
    from server.identity.domain.join_policy import effective_join_policy

    if row is not None:
        join_policy = effective_join_policy(row)
        classification = str(row.get("classification") or "standard")
        visibility = str(row.get("visibility") or "private")
        registered = bool(row.get("active", True))
    else:
        # the row is written at the leader's next boot; until
        # then the map says what it will be
        join_policy = "approval" if entry.restricted else "open"
        classification = "restricted" if entry.restricted else "standard"
        visibility = "private"
        registered = False
    held = _held(org, entry.namespace, classification, grant, creator_grants)
    return {
        "namespace": entry.namespace,
        "kind": "tracker",
        "visibility": visibility,
        "repos": list(entry.repos),
        "classification": classification,
        "join_policy": join_policy,
        "registered": registered,
        "member_role": (grant or {}).get("role", ""),
        "pending_role": (grant or {}).get("pending_role", ""),
        "held_role": held,
        "audience_declared": entry.audience is not None,
        # which rows it reads is admin data: an admin of the namespace sees it
        **(
            {"audience": entry.audience.model_dump()}
            if entry.audience is not None and held == "admin"
            else {}
        ),
    }


def _held(
    org: str,
    namespace: str,
    classification: str,
    grant: dict[str, str] | None,
    creator_grants: GrantMap | None,
) -> str:
    """`_namespace_view`'s `held_role`: the role the caller holds the namespace with. A
    delegated token's is the role its gate admits it at (`authz.delegated_role`): its
    creator's live grant within the token's own claim, and on a restricted namespace also at
    most the token's own grant. Any other caller's is its own active grant, else, off a
    restricted namespace, an inheriting service account's creator's (`authz._lookup_grant`);
    a restricted namespace's gate also needs the token to name it. "" for none."""
    from server.identity.app.namespace_classification import is_restricted_cached

    own = (grant or {}).get("role", "")
    restricted = classification == "restricted" or is_restricted_cached(org, namespace)
    creator = None if creator_grants is None else rank_role(creator_grants.rank(namespace) or 0)
    auth = current_auth()
    if auth is not None and auth.creator:
        role = authz.delegated_role(
            auth,
            org,
            namespace,
            creator=creator,
            own=authz.grant_role(own),
            restricted=restricted,
        )
    elif own:
        return own
    else:
        role = None if restricted else creator
    return "" if role is None else role.name.lower()


async def handle_tracker_source_list(input: TrackerSourceListInput) -> TrackerSourceListOutput:
    from server.settings import settings
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(input.org)
    # The TTL refresh runs on every listing, so a tracker added on another process shows up
    # here without waiting for this process's next tracker read; `fresh` (the page right after
    # its own add) forces a consistent re-read
    await registry_sources.refresh_db_sources(force=bool(input.fresh))
    subject = acting_subject()
    by_key = {ep.key: ep for ep in sources.endpoints_for(input.org).values()}
    entries = sources.namespace_entries_for(input.org)
    names = sorted(entries)
    # A namespace may name a source with no endpoint yet: it is listed by its key's name
    shown = {e.source: sources.key_name(e.source) for e in entries.values()} | {
        k: ep.name for k, ep in by_key.items()
    }
    if not shown:
        return TrackerSourceListOutput(
            sources=[], self_service=bool(settings.tracker_self_service_enabled)
        )
    keys = sorted(shown, key=lambda k: (shown[k], k))
    rows, grants, creator_grants, feeds = await asyncio.gather(
        _directory_rows(input.org, names),
        _caller_grants(input.org, subject, names),
        _creator_grants(input.org),
        _feed_views(input.org, sorted(set(shown.values()))),
    )
    out: list[dict[str, Any]] = []
    for key in keys:
        name, ep = shown[key], by_key.get(key)
        configured = ep is not None and sources.credential_configured(key)
        ns_views = [
            _namespace_view(input.org, e, rows.get(ns), grants.get(ns), creator_grants)
            for ns, e in sorted(entries.items())
            if e.source == key
        ]
        fresh_ns = next((v["namespace"] for v in ns_views if v["classification"] == "standard"), "")
        contract_view, freshness = await asyncio.gather(
            _contract_view(key, name, ep.database if ep else "", configured, org=input.org),
            _freshness(input.org, fresh_ns) if (configured and fresh_ns) else _none(),
        )
        out.append(
            {
                "name": name,
                "origin": sources.source_origin(key),
                "host": ep.host if ep else "",
                "port": ep.port if ep else 0,
                "database": ep.database if ep else "",
                "configured": configured,
                "contract": contract_view,
                "breaker": _breaker_view(key, configured),
                "freshness": freshness,
                "namespaces": ns_views,
                # How the tracker is read — its own tables through a
                # mapping (no secret in it: table and column names), or loom's views
                "mode": "mapping" if (ep is not None and ep.mapping_json) else "views",
                "mapping": _mapping_view(ep.mapping_json if ep is not None else ""),
                # The last feed run (None: none was reported); left out when unread.
                **({} if feeds is None else {"feed": feeds.get(name)}),
            }
        )
    return TrackerSourceListOutput(
        sources=out, self_service=bool(settings.tracker_self_service_enabled)
    )


def _mapping_view(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    import json

    try:
        out = json.loads(raw)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


async def _none() -> dict[str, Any]:
    return {}


# ---- the write ops ---------------------------------------------

# `tracker-<team>` or `qa-<team>`
_NS_RE = re.compile(r"^(?:tracker|qa)-[a-z0-9][a-z0-9-]{1,62}$")
# `Org/repo`, read with `fullmatch`; a part is at most 100 characters, the bound of a
# GitHub repository name (`server.core.github_values.repository`).
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


def _require_self_service() -> None:
    from server.settings import settings

    if not bool(settings.tracker_self_service_enabled):
        raise ValidationError(
            "registering tracker sources from the page is off on this deployment "
            "(LOOM_TRACKER_SELF_SERVICE_ENABLED); ask the operator",
            code="SELF_SERVICE_OFF",
        )


def _repos(sent: list[str], where: str) -> list[str]:
    """The `repos` entries sent at `where`, as they are stored: stripped, the empty ones
    dropped, sorted, each once. An entry that is not Org/repo is refused by its position
    in the list as sent: an entry is any text, so the refusal holds no part of it."""
    kept: set[str] = set()
    for i, entry in enumerate(sent):
        repo = entry.strip()
        if not repo:
            continue
        if not _REPO_RE.fullmatch(repo):
            raise ValidationError(
                f"{where}.{i} must be Org/repo, each part at most 100 characters",
                code="BAD_REPO",
            )
        kept.add(repo)
    return sorted(kept)


_STANDARD_AUDIENCE = "{ns} is a standard tracker namespace; an audience applies to a restricted one"


def _restricted_spec(src: DbSource, name: str, ns: str) -> dict[str, Any]:
    """The registry spec of `ns`, which must be a restricted namespace of source `name`."""
    spec = src.namespaces.get(ns)
    if spec is None:
        raise ValidationError(
            f"{quoted_name(ns)} is not a namespace of tracker source {name!r}",
            code="NOT_A_NAMESPACE",
        )
    if not spec.get("restricted"):
        raise ValidationError(_STANDARD_AUDIENCE.format(ns=quoted_name(ns)), code="BAD_AUDIENCE")
    return spec


def _namespace_specs(input: Any) -> list[dict[str, Any]]:
    """Validated namespace specs: names, repositories, restricted, join rule, and a
    restricted namespace's audience."""
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, spec in enumerate(input.namespaces):
        ns = str(spec.namespace).strip()
        if not _NS_RE.match(ns):
            raise ValidationError(
                f"{ns!r} is not a tracker namespace name "
                "(tracker-<team>, lower-case letters, digits, -)",
                code="BAD_NAMESPACE",
            )
        if ns in seen:
            raise ValidationError(f"{ns} is named twice", code="BAD_NAMESPACE")
        seen.add(ns)
        if spec.audience is not None and not spec.restricted:
            raise ValidationError(
                _STANDARD_AUDIENCE.format(ns=quoted_name(ns)), code="BAD_AUDIENCE"
            )
        specs.append(
            {
                "namespace": ns,
                "repos": _repos(spec.repos, f"namespaces.{n}.repos"),
                "restricted": bool(spec.restricted),
                "join_policy": str(spec.join_policy or ""),
                "audience": spec.audience.model_dump() if spec.audience is not None else None,
            }
        )
    if not specs:
        raise ValidationError("at least one namespace must read the source", code="BAD_NAMESPACE")
    return specs


async def _admit_namespace(org: str, spec: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse a namespace in use, and a standard one over a soft-deleted restricted name:
    the name keeps its restriction (`take_back.kept_join_rule`), and a tracker
    namespace's restriction also decides what its source reads. Returns the soft-deleted
    row the add takes the name back from, or None."""
    from server.identity.app.registration import namespace_row
    from server.identity.domain.take_back import kept_join_rule, soft_deleted

    ns = spec["namespace"]
    if await _namespace_taken(org, ns):
        raise ValidationError(f"{ns} is already in use", code="NAMESPACE_TAKEN")
    row = await namespace_row(org, ns)
    if not spec["restricted"] and kept_join_rule(row):
        raise ValidationError(
            f"{ns} was restricted: add it with restricted: true, or name another namespace",
            code="BAD_NAMESPACE",
        )
    return row if soft_deleted(row) else None


def _join_policy(spec: dict[str, Any], replaces: dict[str, Any] | None) -> str:
    """A namespace's join rule: `approval` for a restricted one, or the `closed` rule of
    the soft-deleted row it takes back; the spec's own rule, `open` by default, otherwise."""
    from server.identity.domain.take_back import kept_join_rule

    if spec["restricted"]:
        return kept_join_rule(replaces) or "approval"
    return str(spec["join_policy"] or "open")


async def _namespace_taken(org: str, namespace: str) -> bool:
    from server.identity.app.registration import namespace_claimable
    from server.tracker.domain import sources

    if sources.namespace_entry(org, namespace) is not None:
        return True
    return not await namespace_claimable(org, namespace, kinds=("tracker", "qa"))


async def _probe_or_refuse(
    *,
    host: str,
    port: int,
    secure: bool,
    database: str,
    user: str,
    password: str,
    key: str,
    refuse_contract: bool = True,
    mapping: Any | None = None,
) -> Any:
    """The three mechanical gates: public host, read-only credential, the record contract — or,
    with a `mapping`, the mapping over the team's own tables. Returns (probe, report); raises a
    ValidationError a person can act on. With `refuse_contract=False` (a dry run) a schema that
    fails the contract comes back as the report — the one refusal a form shows table by table
    rather than as a sentence."""
    from server.tracker.app import onboarding

    why = await onboarding.host_refusal(host)
    if why:
        raise ValidationError(why, code="HOST_REFUSED")
    try:
        probe = await onboarding.probe_credential(
            host=host,
            port=port,
            secure=secure,
            database=database,
            user=user,
            password=password,
            mapping=mapping,
        )
    except onboarding.HostRefused as e:  # The name changed its answer since the check above
        raise ValidationError(str(e), code="HOST_REFUSED") from None
    except onboarding.ReadonlyModeError as e:  # Reachable, but unusable
        raise ValidationError(str(e), code="CREDENTIAL_READONLY_MODE") from None
    except onboarding.ProbeError as e:
        raise ValidationError(str(e), code="SOURCE_UNREACHABLE") from None
    if not probe.grants.read_only:
        raise ValidationError(probe.grants.refusal(user), code="CREDENTIAL_NOT_READONLY")
    if mapping is not None:
        mapped = _mapped_report_or_refuse(key, database, user, mapping, probe, refuse_contract)
        feature_sample.advertise(mapped, probe.feature_samples)
        return probe, mapped
    report = probe.report(key, database)
    feature_sample.advertise(report, probe.feature_samples)
    if not report.ok and refuse_contract:
        raise ValidationError(
            f"{database} does not meet the record contract: {report.summary()} "
            "(docs/features/tracker/record-contract.md)",
            code="CONTRACT_FAILED",
        )
    # The columns are right but a row cannot be read through
    # the view with this credential — every read would fail after "Ready"
    blocked = {t: why for t, why in probe.unreadable.items() if t in record_contract.REQUIRED}
    if report.ok and blocked:
        denied = [t for t, why in blocked.items() if why.startswith("access denied")]
        fix = (
            f"recreate the views as `CREATE OR REPLACE VIEW {database}.<table> DEFINER = "
            f"CURRENT_USER SQL SECURITY DEFINER AS …` so {user!r} needs SELECT on the views "
            "only (a plain view reads with the reader's own privileges)"
            if denied
            else "check the views select without error"
        )
        raise ValidationError(
            f"{user!r} sees the views but cannot read a row through "
            + ", ".join(f"{t} ({why})" for t, why in sorted(blocked.items()))
            + f": {fix}",
            code="VIEWS_NOT_READABLE",
        )
    return probe, report


def _mapped_report_or_refuse(
    key: str, database: str, user: str, mapping: Any, probe: Any, refuse_contract: bool
) -> Any:
    """The mapping checked over the tables it names, and one
    row read through each mapped projection with the credential."""

    report = probe.report(key, database, mapping)
    if not report.ok and refuse_contract:
        raise ValidationError(
            f"the mapping does not fit {database}: {report.summary()}", code="MAPPING_FAILED"
        )
    if report.ok and probe.unreadable:
        denied = sorted(
            {
                mapping.tables[t].source
                for t, why in probe.unreadable.items()
                if why.startswith("access denied") and t in mapping.tables
            }
        )
        fix = (
            "grant it SELECT on " + ", ".join(denied)
            if denied
            else "check each mapped column reads as the type loom expects"
        )
        raise ValidationError(
            f"{user!r} cannot read a row through "
            + ", ".join(f"{t} ({why})" for t, why in sorted(probe.unreadable.items()))
            + f": {fix}",
            code="VIEWS_NOT_READABLE",
        )
    return report


async def _make_admin(org: str, namespace: str, subject: str) -> None:
    from server.identity.app.registration import grant_self_admin

    await grant_self_admin(org, namespace, subject)


async def _register_namespaces(
    org: str, specs: list[dict[str, Any]], taken_back: dict[str, dict[str, Any] | None]
) -> None:
    """Write the directory rows `_planned_namespaces` answers. `taken_back`: each
    namespace's soft-deleted row the add takes back (`_admit_namespace`)."""
    from server.tracker.app.registry import ensure_tracker_registered

    for spec in specs:
        replaces = taken_back.get(spec["namespace"])
        await ensure_tracker_registered(
            org,
            spec["namespace"],
            classification="restricted" if spec["restricted"] else "standard",
            join_policy=_join_policy(spec, replaces),
            taken_back=replaces is not None,
        )


async def _admissible(
    input: Any,
) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any] | None]]:
    """The checks of `tracker.source.add` that read only loom: self-service,
    org, name, namespaces, no clash within the org, the quota. Returns (name, specs, the
    soft-deleted rows taken back)."""
    from server.settings import settings
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_self_service()
    _require_same_org(input.org)
    name = str(input.name).strip().lower()
    if not SOURCE_NAME_RE.fullmatch(name):
        raise ValidationError(
            "source name: 2–32 lower-case letters, digits, - or _, starting with a letter",
            code="BAD_NAME",
        )
    specs = _namespace_specs(input)
    await registry_sources.refresh_db_sources(force=True)
    if (
        sources.key_for(input.org, name) is not None
        or registry_sources.find(input.org, name) is not None
    ):
        raise ValidationError(
            f"a tracker source named {name!r} already exists", code="SOURCE_EXISTS"
        )
    taken_back = {spec["namespace"]: await _admit_namespace(input.org, spec) for spec in specs}
    cap = int(settings.tracker_self_service_max_sources)
    if await registry_sources.active_count(input.org) >= cap:
        raise ValidationError(
            f"this org already holds {cap} self-service tracker sources; retire one or ask the "
            "operator to raise LOOM_TRACKER_SELF_SERVICE_MAX_SOURCES",
            code="SOURCE_QUOTA",
        )
    return name, specs, taken_back


def _planned_namespaces(
    specs: list[dict[str, Any]], taken_back: dict[str, dict[str, Any] | None]
) -> list[dict[str, Any]]:
    """What `_register_namespaces` writes: the answer of an add and of its dry run."""
    out: list[dict[str, Any]] = []
    for spec in specs:
        restricted = bool(spec["restricted"])
        out.append(
            {
                "namespace": spec["namespace"],
                "repos": spec["repos"],
                "classification": "restricted" if restricted else "standard",
                "join_policy": _join_policy(spec, taken_back.get(spec["namespace"])),
                # a restricted namespace without one serves nothing
                **({"audience": spec["audience"]} if restricted else {}),
            }
        )
    return out


async def handle_tracker_source_add(input: TrackerSourceAddInput) -> TrackerSourceAddOutput:
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    name, specs, taken_back = await _admissible(input)
    key = sources.registry_key(input.org, name)
    host = sources.host_of(str(input.host))
    dry_run = bool(input.dry_run)
    mp = _parsed_mapping(input.mapping)
    probe, report = await _probe_or_refuse(
        host=host,
        port=int(input.port),
        secure=bool(input.secure),
        database=str(input.database),
        user=str(input.user),
        password=str(input.password),
        key=key,
        refuse_contract=not dry_run,
        mapping=mp,
    )
    subject = acting_subject()
    if dry_run:
        # Every gate ran, nothing was written; a failing schema
        # comes back with the views that would meet the contract
        return TrackerSourceAddOutput(
            name=name,
            host=host,
            database=str(input.database),
            namespaces=_planned_namespaces(specs, taken_back),
            contract=_contract_shown(report, name),
            roles=list(probe.grants.roles),
            my_role="admin" if subject else "",
            dry_run=True,
            written=False,
            view_templates=record_contract.view_templates(report) if mp is None else {},
            audiences=await _add_audiences(
                input.org, key, str(input.database), report, specs, stored=False
            ),
        )
    src = sources.DbSource(
        org=input.org,
        name=name,
        host=host,
        port=int(input.port),
        secure=bool(input.secure),
        database=str(input.database),
        user=str(input.user),
        password=str(input.password),
        namespaces={
            s["namespace"]: {
                "repos": s["repos"],
                "restricted": s["restricted"],
                "join_policy": s["join_policy"],
                **({"audience": s["audience"]} if s["audience"] is not None else {}),
            }
            for s in specs
        },
        created_by=subject,
        mapping_json=mp.to_json() if mp is not None else "",
    )
    # Checked again under the account claims sign-up and register hold: the probe took time.
    async with accounts_change(input.org, [spec["namespace"] for spec in specs]):
        taken_back = {spec["namespace"]: await _admit_namespace(input.org, spec) for spec in specs}
        # The grants first: a replica that has not loaded the source yet sees them in use.
        if subject:
            for spec in specs:
                await _make_admin(input.org, spec["namespace"], subject)
        # A name taken back before the source: no pass writes its soft-deleted row again.
        back = [spec for spec in specs if taken_back[spec["namespace"]] is not None]
        stored = False

        async def _store() -> None:
            nonlocal stored
            await _register_namespaces(input.org, back, taken_back)
            await registry_sources.insert_source(src)
            stored = True

        # To its end within the claims: a put-back is sent only once the take-backs ended,
        # and an add cut short once its source landed keeps the names.
        try:
            await to_its_end_within_claims(_store(), name=f"tracker.source.add {name}")
        except BaseException:
            if not stored:  # deleted again, so the add can be retried
                from server.identity.app.registration import put_back

                await put_back(taken_back.values())
            raise
        await registry_sources.refresh_db_sources(force=True)
        contract_reports.remember(key, report)
        fresh = [spec for spec in specs if taken_back[spec["namespace"]] is None]
        await _register_namespaces(input.org, fresh, taken_back)
    return TrackerSourceAddOutput(
        name=name,
        host=host,
        database=str(input.database),
        namespaces=_planned_namespaces(specs, taken_back),
        contract=_contract_shown(report, name),
        roles=list(probe.grants.roles),
        my_role="admin" if subject else "",
        audiences=await _add_audiences(
            input.org, key, str(input.database), report, specs, stored=True
        ),
    )


async def _add_audiences(
    org: str,
    key: str,
    database: str,
    report: Any,
    specs: list[dict[str, Any]],
    *,
    stored: bool,
) -> list[AudienceCheck]:
    """The audience check of each restricted namespace an add names, whose caller becomes
    the admin of them all; the declared containers are read only from a `stored` source."""
    entries = [
        NamespaceEntry(
            org=org,
            namespace=s["namespace"],
            source=key,
            repos=tuple(s["repos"]),
            restricted=bool(s["restricted"]),
            audience=Audience.model_validate(s["audience"]) if s["audience"] is not None else None,
        )
        for s in specs
    ]
    deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
    return await audience_checks(
        key,
        database,
        report,
        entries,
        admin={e.namespace for e in entries},
        deadline=deadline,
        stored=stored,
    )


def _parsed_mapping(raw: Any) -> Any:
    """A submitted or stored mapping, parsed; None for none."""
    from server.tracker.domain import mapping

    try:
        return mapping.parse(raw)
    except (mapping.MappingError, ValueError, TypeError) as e:
        raise ValidationError(f"mapping: {e}", code="BAD_MAPPING") from None


async def handle_tracker_source_inspect(
    input: TrackerSourceInspectInput,
) -> TrackerSourceInspectOutput:
    """Connect with the read-only credential and say what the
    database holds — its tables and columns — and a first mapping onto loom's
    logical model. Writes nothing; the same host and credential gates as add."""
    from server.tracker.app import onboarding
    from server.tracker.domain import automap, sources

    _require_self_service()
    _require_same_org(input.org)
    # Before a source name is resolved or a host connected to: a refused entry reaches neither.
    repos = _repos(input.repos, "repos")
    if str(input.name or "").strip():
        _, src = await _authority(input.org, str(input.name).strip().lower(), "one")
        host, port, secure, database = src.host, src.port, src.secure, src.database
        user, password = src.user, src.password
    else:
        if not all(str(v).strip() for v in (input.host, input.database, input.user)):
            raise ValidationError("host, database and user are required", code="BAD_INPUT")
        host, port, secure = sources.host_of(str(input.host)), int(input.port), bool(input.secure)
        database, user, password = str(input.database), str(input.user), str(input.password)
    why = await onboarding.host_refusal(host)
    if why:
        raise ValidationError(why, code="HOST_REFUSED")
    try:
        probe = await onboarding.probe_credential(
            host=host,
            port=port,
            secure=secure,
            database=database,
            user=user,
            password=password,
            inspect=True,
        )
    except onboarding.HostRefused as e:
        raise ValidationError(str(e), code="HOST_REFUSED") from None
    except onboarding.ReadonlyModeError as e:
        raise ValidationError(str(e), code="CREDENTIAL_READONLY_MODE") from None
    except onboarding.ProbeError as e:
        raise ValidationError(str(e), code="SOURCE_UNREACHABLE") from None
    if not probe.grants.read_only:
        raise ValidationError(probe.grants.refusal(user), code="CREDENTIAL_NOT_READONLY")
    proposal = automap.propose(probe.tables, database=database, repos=repos)
    return TrackerSourceInspectOutput(
        host=host,
        database=database,
        tables=probe.tables,
        roles=list(probe.grants.roles),
        proposal=proposal,
    )


async def handle_tracker_source_set_mapping(
    input: TrackerSourceSetMappingInput,
) -> TrackerSourceSetMappingOutput:
    """Change a registered tracker's mapping — the same
    checks as add (mapping over the live tables, a row read through each),
    then a new version of its registry row. `mapping: null` returns it to
    the views case."""
    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "every")
    mp = _parsed_mapping(input.mapping)
    dry_run = bool(input.dry_run)
    _probe, report = await _probe_or_refuse(
        host=src.host,
        port=src.port,
        secure=src.secure,
        database=src.database,
        user=src.user,
        password=src.password,
        key=key,
        refuse_contract=not dry_run,
        mapping=mp,
    )
    if not dry_run:
        await registry_sources.insert_source(
            dataclasses.replace(src, mapping_json=mp.to_json() if mp is not None else "")
        )
        await registry_sources.refresh_db_sources(force=True)
        contract_reports.remember(key, report)
    return TrackerSourceSetMappingOutput(
        name=name, contract=_contract_shown(report, name), dry_run=dry_run, written=not dry_run
    )


async def handle_tracker_source_set_audience(
    input: TrackerSourceSetAudienceInput,
) -> TrackerSourceSetAudienceOutput:
    """Declare which restricted rows one restricted namespace of a registered tracker
    reads. Refuses a namespace the source does not have (`NOT_A_NAMESPACE`), a standard
    one (`BAD_AUDIENCE`), and a caller who does not administer it. The answer carries
    `audience_check`, the check `tracker.source.check` shows an admin: what admits each
    restricted table the source provides, which declared containers no row carries, and
    values on a table with no `audience` column. Its findings refuse nothing. A new
    version of the registry row, read again after the check, carries every other
    namespace and the credential as they were. `audience: null` removes it, and the
    namespace then serves nothing."""
    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "one")
    ns = str(input.namespace).strip()
    _restricted_spec(src, name, ns)
    auth = current_auth()
    if auth is not None:
        await _require_admin(auth, input.org, ns)
    deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
    report = await _report_within(key, src.database, deadline)
    check = await audience_check(key, src.database, report, ns, input.audience, deadline=deadline)
    if not input.dry_run:
        # The check can take seconds: a write another admin made meanwhile (another
        # namespace's audience, a rotation) is in the row read now, and is kept.
        await registry_sources.refresh_db_sources(force=True)
        src = _registered(input.org, name)
        spec = _restricted_spec(src, name, ns)
        kept = {k: v for k, v in spec.items() if k != "audience"}
        if input.audience is not None:
            kept["audience"] = input.audience.model_dump()
        await registry_sources.insert_source(
            dataclasses.replace(src, namespaces={**src.namespaces, ns: kept})
        )
        await registry_sources.refresh_db_sources(force=True)
    return TrackerSourceSetAudienceOutput(
        name=name,
        namespace=ns,
        audience=input.audience,
        check=check,
        dry_run=bool(input.dry_run),
        written=not input.dry_run,
    )


# The dashboard shows `problem`: it says "private", as the Trackers list does.
_NO_AUDIENCE = (
    "private namespace {ns} declares no audience; it serves nothing until a namespace admin "
    "declares one"
)


def _remaining(deadline: float) -> float:
    return max(0.05, deadline - time.monotonic())


async def _report_within(key: str, database: str, deadline: float) -> Any:
    """The source's contract report: the cached one, else a check under `deadline`;
    None when the source does not answer in time."""
    cached = contract_reports.cached(key)
    if cached is not None:
        return cached
    try:
        return await asyncio.wait_for(contract.check_shared(key, database), _remaining(deadline))
    except Exception as e:  # noqa: BLE001 — the audience check reports what it could not read
        logger.warning("tracker audience check %s: no contract report: %s", key, type(e).__name__)
        return None


async def audience_check(
    key: str,
    database: str,
    report: Any,
    namespace: str,
    audience: Audience | None,
    *,
    deadline: float,
) -> AudienceCheck:
    """Whether a restricted namespace of the source keyed `key` serves under `audience`,
    and what each restricted table the source provides is admitted by, for an admin of the
    namespace. It fails only without an audience; declared containers no row carries are
    named. A read that fails or runs past `deadline` leaves a note."""
    containers = audience.containers if audience is not None else []
    present = await _containers_found(key, database, report, containers, deadline=deadline)
    return _audience_verdict(report, namespace, audience, admin=True, present=present)


async def audience_checks(
    key: str,
    database: str,
    report: Any,
    entries: Iterable[NamespaceEntry],
    *,
    admin: Collection[str],
    deadline: float,
    stored: bool = True,
) -> list[AudienceCheck]:
    """`audience_check` for every restricted namespace of `entries` that reads the source
    keyed `key`, with one read of the containers they declare; `admin` names those whose
    unmatched containers are listed. A source not `stored` yet (an add's dry run) has no
    credential to read the containers with: they are left unchecked."""
    restricted = sorted(
        (e for e in entries if e.source == key and e.restricted), key=lambda e: e.namespace
    )
    containers = sorted({c for e in restricted if e.audience for c in e.audience.containers})
    present = await _containers_found(
        key, database, report, containers, deadline=deadline, stored=stored
    )
    return [
        _audience_verdict(
            report, e.namespace, e.audience, admin=e.namespace in admin, present=present
        )
        for e in restricted
    ]


async def _containers_found(
    key: str,
    database: str,
    report: Any,
    containers: list[str],
    *,
    deadline: float,
    stored: bool = True,
) -> set[str] | str:
    """Which of `containers` the source's rows carry, or the note that says why they were
    not read."""
    if report is None:
        return "containers unchecked: the source did not answer"
    if not containers:
        return set()
    if not stored:
        return "containers unchecked: the source is not added yet"
    try:
        present = await asyncio.wait_for(
            source_health.containers_present(
                key, database, report, containers, max_execution_s=_remaining(deadline)
            ),
            _remaining(deadline),
        )
    except Exception as e:  # noqa: BLE001 — the check reports what it could not read
        return f"containers unchecked: {type(e).__name__}"
    if report.provides("slack_incidents") and restricted_repo("incident"):
        present.add(restricted_repo("incident"))  # it admits the incident lifecycle table
    return present


def _reach_words(r: Reach) -> str:
    """What admits a table, in the check's words: `containers`, `values`,
    `containers+values`, `configured container`, or `not covered`."""
    if r.whole:
        return "configured container"
    named = (("containers", r.containers), ("values", r.values))
    return "+".join(w for w, on in named if on) or "not covered"


def _audience_verdict(
    report: Any,
    namespace: str,
    audience: Audience | None,
    *,
    admin: bool,
    present: set[str] | str,
) -> AudienceCheck:
    """One namespace's check, from the source's report and the containers its rows carry
    (`present`, or the note that says why they were not read)."""
    if audience is None:
        return AudienceCheck(
            namespace=namespace, declared=False, ok=False, problem=_NO_AUDIENCE.format(ns=namespace)
        )
    out = AudienceCheck(
        namespace=namespace,
        declared=True,
        ok=True,
        containers=len(audience.containers),
        values=len(audience.values),
    )
    if report is not None:
        for table in sorted(t for t in RESTRICTED_ONLY if report.provides(t)):
            column = report.has_column(table, "audience")
            out.tables[table] = _reach_words(
                reach(table, audience.containers, audience.values, audience_column=column)
            )
            if audience.values and not column:
                out.notes.append(f"values match nothing in {table}: it has no audience column")
    if isinstance(present, str):
        # the note concerns a namespace that names containers, or one whose tables are
        # left out because the source did not answer
        if audience.containers or report is None:
            out.notes.append(present)
        return out
    unmatched = sorted(set(audience.containers) - present)
    out.unmatched_count = len(unmatched)
    out.unmatched_containers = unmatched if admin else []
    return out


async def _administered(org: str, entries: Iterable[NamespaceEntry]) -> set[str]:
    """The namespaces of `entries` the caller administers; all of them with auth off.
    It decides what an answer shows and refuses nothing, so a read it could not make is
    not left noted for a later refusal (`fail_closed`)."""
    from server.auth.fail_closed import reset, unreadable

    flagged = {e.namespace: e.restricted for e in entries}
    auth = current_auth()
    if auth is None:
        return set(flagged)
    was = unreadable()
    try:
        return {ns for ns in sorted(flagged) if await _admits(auth, org, ns, flagged=flagged[ns])}
    finally:
        if not was:
            reset()


# How much of a source a caller must administer: inspecting it reads its
# credential, one namespace; rotating, remapping or retiring it changes what
# every namespace of it reads, all of them.
Need = Literal["one", "every"]


def _decides(need: Need, admitted: list[bool]) -> bool:
    return any(admitted) if need == "one" else all(admitted)


async def _authority(org: str, name: str, need: Need) -> tuple[str, DbSource]:
    """The source's key and registry row, once the caller administers what `need` names
    of its namespaces (`_admits`). A source the operator's JSON owns is retired by
    editing the deployment, not from the page; another org's source of the name is
    refused as an unknown one is."""
    from server.auth.fail_closed import note_answered_unverified, reset, unreadable
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(org)
    await registry_sources.refresh_db_sources(force=True)
    key = _key(org, name)
    if sources.source_origin(key) == "config":
        raise ValidationError(
            f"{name!r} comes from the deployment's configuration; change it there and swap",
            code="SOURCE_FROM_CONFIG",
        )
    src = _registered(org, name)
    auth = current_auth()
    if auth is None:
        return key, src  # auth off: dev mode
    subject, _ = current_caller()
    # Names no namespace: the caller may not see them all.
    refusal = f"principal {subject!r} does not administer tracker source {name!r}"
    if not src.namespaces:
        # A row whose namespaces did not parse names none, and nobody
        # administers none (`all([])` would admit it).
        raise AuthInsufficientError(refusal)
    admitted: list[bool] = []
    failed: list[bool] = []
    for ns, spec in sorted(src.namespaces.items()):
        reset()
        admitted.append(await _admits(auth, org, ns, flagged=bool(spec.get("restricted"))))
        failed.append(unreadable())
    if not _decides(need, admitted):
        # The server's refusal only when the reads that failed decided it.
        if _decides(need, [a or f for a, f in zip(admitted, failed, strict=True)]):
            note_answered_unverified()
        # The note where the role wielded would administer what `need` names.
        wielded = [
            a or await authz.wielding_admits_read(auth, Role.ADMIN, org, ns)
            for a, ns in zip(admitted, sorted(src.namespaces), strict=True)
        ]
        noted = _decides(need, wielded)
        raise AuthInsufficientError(authz.unwielded_note(refusal, noted, auth))
    return key, src


def _registered(org: str, name: str) -> DbSource:
    """The registry row of `name` as last refreshed; refuses a source that is not
    registered."""
    from server.tracker.app import registry_sources

    src = registry_sources.find(org, name)
    if src is None:
        raise ValidationError(f"{name!r} is not a registered tracker source", code="NOT_A_SOURCE")
    return src


async def _require_admin(auth: AuthInfo, org: str, namespace: str) -> None:
    """Refuse a caller who does not administer `namespace`, a restricted namespace of a
    source (`_admits`). A refusal a failed read made is the server's (`fail_closed`)."""
    from server.auth.fail_closed import refused_unverified, reset

    reset()  # this decision's own reads, not an earlier one's in the request
    if not await _admits(auth, org, namespace, flagged=True):
        refused_unverified()
        subject, _ = current_caller()
        raise AuthInsufficientError(
            f"principal {quoted_name(subject)} does not administer tracker namespace "
            f"{quoted_name(namespace)}"
        )


async def _admits(auth: AuthInfo, org: str, namespace: str, *, flagged: bool) -> bool:
    """Whether the caller administers one namespace of a source: a standard one
    by the gate at admin (a live grant, or a token whose admin role covers it),
    a restricted one by `_administers_restricted`. Restricted when the directory
    says so, as every read decides it, or, while its row is not written yet, when
    the source registered it so (`flagged`), so a missing row does not open it.
    An unreadable classification refuses, noted as the server's."""
    from server.auth.directory import ClassificationUnavailable, directory
    from server.auth.fail_closed import note_unreadable
    from server.identity.app.registration import namespace_row

    try:
        restricted = await directory().is_restricted(org, namespace)
        if flagged and not restricted:
            # The row read here may be newer than the classification snapshot.
            row = await namespace_row(org, namespace)
            restricted = row is None or row.get("classification") == "restricted"
    except ClassificationUnavailable:
        note_unreadable()
        return False
    except Exception as e:  # noqa: BLE001 — an unreadable directory row must refuse
        logger.warning("tracker source: directory row of %s/%s unreadable: %s", org, namespace, e)
        note_unreadable()
        return False
    if not restricted:
        return await authz.row_in_scope(org, namespace, Role.ADMIN, hides_answer=False)
    administers = await _administers_restricted(auth, org, namespace)
    if administers:
        # Decided here and not by the gate, which notes what it admits: a stored answer
        # of the call records this check too.
        authz.note_admitted(auth, org, namespace, Role.ADMIN)
    return administers


async def _administers_restricted(auth: AuthInfo, org: str, namespace: str) -> bool:
    """`authz._check_restricted` at admin, mirrored rule for rule but the naming
    rule; the rules and why: docs/architecture/security.md, Restricted namespaces."""
    from server.auth.delegation import creator_account_active, write_ceiling

    if not settings.restricted_serve or auth.org != org:
        return False
    # A trusted caller acting for a subject carries its own claims, not the
    # subject's: it is held to the naming rule the subject's registration lifts.
    if auth.impersonated_by and not authz.names_namespace(auth, org, namespace):
        return False
    own = write_ceiling(auth, org, namespace)
    if own is None or own.value < Role.ADMIN.value:
        return False
    if not await _holds_admin(org, namespace, auth.subject):
        return False
    if auth.creator:
        if not await creator_account_active(org, auth.creator):
            return False
        return await _holds_admin(org, namespace, auth.creator)
    return True


async def _holds_admin(org: str, namespace: str, subject: str) -> bool:
    grant = await authz.grant_role_for(org, namespace, subject)
    return grant is not None and grant.value >= Role.ADMIN.value


_DB_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


async def handle_tracker_contract(input: TrackerContractInput) -> TrackerContractOutput:
    """The contract before a connection — the tables, their
    columns with what each holds, a blank view per table and each template's
    inputs; with `source`, each template's readiness on that source."""

    _require_same_org(input.org)
    database = str(input.database or "").strip()
    out = record_contract.catalogue(database if _DB_RE.match(database) else "<database>")
    name = str(input.source or "").strip().lower()
    report = await _viewable_report(input.org, name) if name else None
    return TrackerContractOutput(
        **out,
        readiness=template_readiness(report),
        current=[
            CurrentRuleView(table=table, **rule.model_dump(), text=rule_text(table))
            for table, rule in CURRENT.items()
        ],
        version_rule=VERSION_RULE,
    )


async def _viewable_report(org: str, name: str) -> record_contract.ContractReport | None:
    """`name`'s contract report, cached or checked now within the check's budget, for a
    caller who may view one of the namespaces of the source `org` knows by that name;
    None when the source does not answer. Any other caller gets the answer an unknown
    name gets, which confirms no source: another org's source and namespaces of the same
    name grant nothing."""
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    unknown = ValidationError(f"{name!r} is not a configured tracker source", code="NOT_A_SOURCE")
    await registry_sources.refresh_db_sources()
    key = sources.key_for(org, name)
    if key is None:
        raise unknown
    entries = sources.namespace_entries_for(org)
    namespaces = sorted(ns for ns, e in entries.items() if e.source == key)
    ep = sources.endpoint(key)
    viewable = False
    for ns in namespaces:
        if await authz.row_in_scope(org, ns, Role.VIEWER):
            viewable = True
            break
    if ep is None or not viewable:
        raise unknown
    rep = contract_reports.cached(key)
    if rep is not None or not sources.credential_configured(key):
        return rep
    try:
        return await asyncio.wait_for(
            contract.check_shared(key, ep.database),
            timeout=settings.tracker_contract_check_budget_s,
        )
    except Exception as e:  # noqa: BLE001 — readiness answers unchecked, not a 500
        degradations.partial("tracker", "contract_unchecked", e)
        logger.info("tracker.contract: contract check of %r did not answer: %s", name, e)
        return None


def id_basis(
    report: record_contract.ContractReport,
) -> tuple[Literal["upstream_id", "source_id"], str]:
    """What a source's item ids follow, and what that means for a moved item: the
    `stable_ids` feature, its `upstream_id` columns present at their types, through the
    source's views or its mapping, and real data in a sampled row."""
    if report.features.get("stable_ids", False):
        return "upstream_id", ""
    held = " (item_aliases present)" if report.provides("item_aliases") else ""
    return "source_id", f"ids follow source_id; moves need item_aliases{held}"


async def dangling_edges(
    key: str, database: str, report: record_contract.ContractReport, *, deadline: float
) -> DanglingEdges:
    """The dangling edges of a bounded sample of the edges of the source keyed `key`,
    added to `loom.tracker.edges_dropped` once per check. A read that fails or runs past
    `deadline` leaves a note."""
    try:
        sample = await asyncio.wait_for(
            source_health.dangling_edge_sample(
                key,
                database,
                report,
                int(settings.tracker_feature_sample_rows),
                max_execution_s=_remaining(deadline),
            ),
            _remaining(deadline),
        )
    except Exception as e:  # noqa: BLE001 — the check reports what it could not read
        return DanglingEdges(note=f"unchecked: {type(e).__name__}")
    for reason, n in sorted(sample.by_reason.items()):
        record_tracker_edges_dropped(reason=reason, n=n)
    logger.info(
        "tracker.source.check: %d of %d sampled edges dangle", sample.dangling, sample.sampled
    )
    return DanglingEdges(
        sampled=sample.sampled, dangling=sample.dangling, by_reason=sample.by_reason
    )


async def handle_tracker_source_check(input: TrackerSourceCheckInput) -> TrackerSourceCheckOutput:
    from server.settings import settings
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(input.org)
    await registry_sources.refresh_db_sources()
    name = str(input.name).strip().lower()
    key = sources.key_for(input.org, name)
    ep = sources.endpoint(key) if key is not None else None
    if key is None or ep is None or not sources.credential_configured(key):
        raise ValidationError(
            f"{name!r} is not a configured tracker source (endpoint or credential missing)",
            code="NOT_A_SOURCE",
        )
    # One deadline for the contract read and every audience check after it
    deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
    entries = [e for e in sources.namespace_entries_for(input.org).values() if e.source == key]
    admin = await _administered(input.org, entries)
    try:
        rep = await asyncio.wait_for(
            contract.check_shared(key, ep.database), timeout=_remaining(deadline)
        )
    except Exception as e:  # noqa: BLE001 — the source did not answer
        # A viewer reads the summary: the error's kind; the driver's text is logged.
        logger.warning("tracker.source.check %s: unreachable: %s: %s", key, type(e).__name__, e)
        return TrackerSourceCheckOutput(
            name=name,
            database=ep.database,
            reachable=False,
            contract={"ok": None, "summary": f"unreachable: {caller_text(e)}"[:300]},
            audiences=await audience_checks(
                key, ep.database, None, entries, admin=admin, deadline=deadline
            ),
            readiness=template_readiness(None),
        )
    basis, note = id_basis(rep)
    checks = audience_checks(key, ep.database, rep, entries, admin=admin, deadline=deadline)
    # the dangling counts describe the source's data: an admin of one of its namespaces
    # reads them, sampled beside the audience checks under the same deadline
    dangling: DanglingEdges | None = None
    if current_auth() is None or admin:
        audiences, dangling = await asyncio.gather(
            checks, dangling_edges(key, ep.database, rep, deadline=deadline)
        )
    else:
        audiences = await checks
    return TrackerSourceCheckOutput(
        name=name,
        database=ep.database,
        reachable=True,
        contract=_contract_shown(rep, name),
        view_templates=record_contract.view_templates(rep),
        audiences=audiences,
        readiness=template_readiness(rep),
        id_basis=basis,
        id_note=note,
        dangling_edges=dangling,
    )


async def handle_tracker_source_rotate(
    input: TrackerSourceRotateInput,
) -> TrackerSourceRotateOutput:
    from datetime import UTC, datetime

    from server.tracker.app import registry_sources
    from server.tracker.store.source import qa_intel

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "every")
    _probe, report = await _probe_or_refuse(
        host=src.host,
        port=src.port,
        secure=src.secure,
        database=src.database,
        user=str(input.user),
        password=str(input.password),
        key=key,
        # a mapped source is checked through its own mapping, as add did
        mapping=_parsed_mapping(src.mapping_json) if src.mapping_json else None,
    )
    # Only the credential changes: the new version row carries every other
    # column (the mapping above all) forward
    rotated = dataclasses.replace(src, user=str(input.user), password=str(input.password))
    await registry_sources.insert_source(rotated)
    await registry_sources.refresh_db_sources(force=True)
    await qa_intel.forget(key)
    contract_reports.remember(key, report)
    return TrackerSourceRotateOutput(
        name=name,
        contract=_contract_shown(report, name),
        rotated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )


def source_add_audit_subject(input: TrackerSourceAddInput, response: Any) -> dict[str, Any]:
    """What an add's audit row records: the request without the password, with
    the name and host as stored. `loom.audit_log` outlives the source and must
    hold no secret."""
    subject = input.model_dump(mode="json", exclude={"password"})
    subject["name"] = response["name"]
    subject["host"] = response["host"]
    return subject


def source_rotate_audit_subject(input: TrackerSourceRotateInput, response: Any) -> dict[str, Any]:
    """What a rotation's audit row records: which source and the new user, never
    the password."""
    return {"org": input.org, "name": response["name"], "user": input.user}


async def handle_tracker_source_remove(
    input: TrackerSourceRemoveInput,
) -> TrackerSourceRemoveOutput:
    from server.tracker.app import registry_sources
    from server.tracker.store.source import qa_intel

    _require_self_service()
    name = str(input.name).strip().lower()
    if str(input.confirm).strip().lower() != name:
        raise ValidationError(
            f"type the source name ({name}) in `confirm` to retire it", code="CONFIRM_REQUIRED"
        )
    # Retiring deletes every namespace of the source without `namespace.delete`'s
    # own ADMIN gate, so the caller must administer all of them.
    key, src = await _authority(input.org, name, "every")
    deactivated = await registry_sources.deactivate_source(input.org, name)
    await registry_sources.refresh_db_sources(force=True)
    await qa_intel.forget(key)
    await _forget_feed(input.org, name)
    retired: list[str] = []
    held: list[str] = []
    for ns in sorted(src.namespaces):
        try:
            # Each namespace.delete records its own removal.
            with governance_journal.not_journalled("tracker.source.remove"):
                out = await namespace_ops.handle_namespace_delete(
                    NamespaceDeleteInput(org=input.org, namespace=ns)
                )
            if getattr(out, "deleted", False):
                retired.append(ns)
        except LegalHoldError:
            held.append(ns)  # kept with its documents while the hold is active
        except Exception as e:  # noqa: BLE001 — the source is retired either way
            logger.warning(
                "tracker.source.remove: namespace %s/%s not retired: %s", input.org, ns, e
            )
    return TrackerSourceRemoveOutput(
        name=name,
        deactivated=deactivated,
        namespaces_retired=retired,
        namespaces_under_legal_hold=held,
    )


__all__ = [
    "handle_tracker_contract",
    "handle_tracker_source_inspect",
    "handle_tracker_source_set_mapping",
    "handle_tracker_source_add",
    "handle_tracker_source_check",
    "handle_tracker_source_list",
    "handle_tracker_source_remove",
    "handle_tracker_source_rotate",
    "handle_tracker_source_set_audience",
    "audience_check",
    "audience_checks",
    "record_feed_run",
    "source_add_audit_subject",
    "source_rotate_audit_subject",
]
