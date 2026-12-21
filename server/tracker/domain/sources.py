"""Where a tracker namespace's record lives.

A tracker *source* is one ClickHouse endpoint and database that holds the record
contract (`docs/features/tracker/record-contract.md`); a tracker *namespace* belongs to
one org and names the source it reads, the repositories it may name in a predicate, and
whether it is restricted. Sources come from two inputs:

    LOOM_TRACKER_SOURCES_JSON      {"sources": {name: {host, port, secure, database}},
                                    "namespaces": {ns: {org, source, repos, restricted,
                                                        audience?}}}
    LOOM_TRACKER_CREDENTIALS_JSON  {name: {user, password}}        (a secret)

and the self-service registry (`tracker.source.add`), one row per (org, name).

Every source has a key unique in the deployment: an operator source's name, or
`<org>/<name>` for a registry row (`registry_key`). An operator source serves the one org
its namespace entries name. Within an org, the operator's source wins by name over the
registry row of the same name, and the operator's namespace entry wins by namespace;
across orgs nothing collides.

Everything here is pure configuration parsing: no I/O, no client. The client
(`server/tracker/store/source/qa_intel.py`) asks for an endpoint and a credential by
source key; the directory (`server/tracker/domain/namespaces.py`) asks for the
namespace entries.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from server.settings import Settings, settings
from server.tracker.domain.scope import Audience

log = logging.getLogger("loom.tracker.sources")

# the source the default tracker record is configured under
DEFAULT_SOURCE = "qa"
# A registered source's name: 2-32 lower-case letters, digits, - or _, starting
# with a letter (matched whole, with fullmatch). Document sources
# (`knowledge.source.add`) take the same rule.
SOURCE_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")

_SETTING = "LOOM_TRACKER_SOURCES_JSON"

_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.error(message)


def reset_for_tests() -> None:
    """Forget the warnings logged and the merged map built, so the next read parses the
    settings again and logs each warning anew."""
    global _memo
    _warned.clear()
    _memo = None


@dataclass(frozen=True)
class TrackerEndpoint:
    """One ClickHouse service and database that holds the record contract."""

    # The name its org knows it by
    name: str
    host: str
    port: int = 8443
    secure: bool = True
    # No default database — every tracker names its own
    database: str = ""
    # The tracker's schema mapping as canonical JSON; '' = the
    # database exposes loom's logical tables directly (views)
    mapping_json: str = ""
    # The tracker's CI-checks history — a FROM clause (a table
    # or table function) and the repository whose CI it is; '' = none here
    checks_from: str = ""
    checks_repo: str = ""
    # The tracker's bisect conventions — which path prefixes are
    # source code (ClickHouse: ("src/",)); () = any path outside docs/tests/CI
    code_prefixes: tuple[str, ...] = ()
    # the tracker's own names for contract columns: (table, contract column,
    # live column); () = the tables use the contract's names
    column_renames: tuple[tuple[str, str, str], ...] = ()
    # The one org it serves; "" for an operator source no namespace entry names
    org: str = ""
    # Unique in the deployment: an operator source's name, or `registry_key(org, name)`
    # for a registry row. Its client, breaker and contract report are keyed by it.
    key: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host.strip()) and bool(self.database.strip())


@dataclass(frozen=True)
class NamespaceEntry:
    """A tracker namespace's row in the source map: one org's."""

    org: str
    namespace: str
    # The key of the source it reads (`TrackerEndpoint.key`)
    source: str
    repos: tuple[str, ...]
    restricted: bool
    # A restricted namespace's declared audience; None serves nothing there
    audience: Audience | None = None


@dataclass(frozen=True)
class DbSource:
    """A self-service source: the entry an operator would have written, as a
    `loom.qa_sources` row holds it (the password decrypted)."""

    org: str
    name: str
    host: str
    port: int
    secure: bool
    database: str
    user: str
    password: str
    # namespace → {"repos": [...], "restricted": bool, "join_policy": "" | open | approval,
    #              "audience"?: {"containers": [...], "values": [...]}}
    namespaces: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_by: str = ""
    # The tracker's schema mapping as JSON ('' = loom's logical
    # tables exposed directly, the views case)
    mapping_json: str = ""
    # When the source was registered; None until the first row is written.
    # Every later version row (rotate, set_mapping, retire) carries it.
    created_at: datetime | None = None


def registry_key(org: str, name: str) -> str:
    """The key of an org's registry row. A source name holds no '/', so no registry key
    is an operator source's name."""
    return f"{org}/{name}"


def key_name(key: str) -> str:
    """The name an org knows a source by, from its key: an operator source's key is its
    name, and a registry key ends in it (`registry_key`)."""
    return key.rpartition("/")[2]


def host_of(raw: str) -> str:
    """The bare hostname of a host setting: `https://x.example/` and
    `x.example` name the same service (the first value was
    written as a URL, and the client wants a host). Userinfo (`user:pass@`)
    is dropped: the credential is its own field, never part of the host."""
    value = (raw or "").strip()
    if "://" in value:
        value = value.split("://", 1)[1]
    authority = value.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    return authority.rsplit("@", 1)[-1].split(":", 1)[0].strip()


def _json_object(raw: str, setting: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001 — a malformed setting is ignored, warned once
        _warn_once(setting, f"{setting} is not valid JSON; its entries are ignored")
        return {}
    if not isinstance(data, dict):
        _warn_once(setting, f"{setting} is not a JSON object; its entries are ignored")
        return {}
    return data


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    raw = data.get(name)
    return raw if isinstance(raw, dict) else {}


def _org_of(raw: Any) -> str:
    """The org a namespace entry names; "" for none or a value that is not a string."""
    org = raw.get("org") if isinstance(raw, dict) else None
    return org.strip() if isinstance(org, str) else ""


def _entry_orgs(data: dict[str, Any]) -> set[str]:
    return {org for raw in _section(data, "namespaces").values() if (org := _org_of(raw))}


_registered: list[DbSource] = []
# Bumped by every snapshot `set_registered` installs: the merged map is rebuilt from it
_generation = 0


def set_registered(rows: list[DbSource]) -> None:
    """Replace the self-service registry's snapshot (the refresh of
    `loom.qa_sources` in `server/tracker/app/registry_sources.py` calls it)."""
    global _registered, _generation
    _registered = list(rows)
    _generation += 1


def registered() -> list[DbSource]:
    """The self-service registry's snapshot, every org's rows. Empty until the first
    refresh, and empty when self-service is off."""
    return list(_registered) if bool(settings.tracker_self_service_enabled) else []


# --- the operator's JSON ------------------------------------------------------


@dataclass(frozen=True)
class _Operator:
    sources: dict[str, Any]  # name -> raw entry, for each source that may serve
    entries: dict[tuple[str, str], dict[str, Any]]  # (org, namespace) -> raw entry
    source_org: dict[str, str]  # name -> the org its entries name, "" for none
    refused: frozenset[str]  # sources named by entries of two orgs: they serve none
    orgs: frozenset[str]  # every org an entry names


def _operator(text: str) -> _Operator:
    """The operator JSON: sources by name, namespace entries by (org, namespace), and each
    source's org. A namespace entry without a string `org` is warned once and dropped, and
    so is a source name with '/'. A source whose entries name two orgs is warned once and
    serves none: it and its entries are dropped."""
    data = _json_object(text, _SETTING)
    sources: dict[str, Any] = {}
    for raw_name, raw in _section(data, "sources").items():
        name = str(raw_name or "").strip()
        if "/" in name:
            _warn_once(
                f"source-name:{name}",
                f'{_SETTING} source {name!r}: a source name has no "/"; it does not serve',
            )
        elif name:
            sources[name] = raw
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    orgs_of: dict[str, set[str]] = {}
    for raw_ns, raw in _section(data, "namespaces").items():
        ns = str(raw_ns or "").strip()
        if not ns:
            continue
        if not isinstance(raw, dict):
            _warn_once(f"ns:{ns}", f"{_SETTING} namespace {ns!r} is not an object")
            continue
        org = _org_of(raw)
        if not org:
            _warn_once(
                f"ns-org:{ns}",
                f'{_SETTING} namespace {ns!r} names no org; it does not serve (add "org")',
            )
            continue
        entries[(org, ns)] = raw
        name = str(raw.get("source") or "").strip()
        if name in sources:
            orgs_of.setdefault(name, set()).add(org)
    source_org: dict[str, str] = {}
    refused: set[str] = set()
    for name in sources:
        orgs = sorted(orgs_of.get(name, ()))
        if len(orgs) > 1:
            _warn_once(
                f"source-orgs:{name}",
                f"{_SETTING} source {name!r} is named by namespaces of orgs {orgs[0]!r} and "
                f"{orgs[1]!r}; a source serves one org, so it serves none",
            )
            refused.add(name)
        else:
            source_org[name] = orgs[0] if orgs else ""
    return _Operator(
        sources={n: raw for n, raw in sources.items() if n not in refused},
        entries=entries,
        source_org=source_org,
        refused=frozenset(refused),
        orgs=frozenset(_entry_orgs(data)),
    )


# --- the parser (one for every source) ------------------------------------------


def _endpoint_from_json(key: str, name: str, org: str, raw: Any) -> TrackerEndpoint | None:
    if not isinstance(raw, dict):
        _warn_once(f"source:{key}", f"{_SETTING} source {key!r} is not an object")
        return None
    host = host_of(str(raw.get("host") or ""))
    database = str(raw.get("database") or "").strip()
    if not host or not database:
        _warn_once(
            f"source:{key}",
            f"{_SETTING} source {key!r} needs `host` and `database`; ignored",
        )
        return None
    try:
        port = int(raw.get("port") or 8443)
    except (TypeError, ValueError):
        port = 8443
    checks: dict[str, Any] = raw["checks"] if isinstance(raw.get("checks"), dict) else {}
    bisect: dict[str, Any] = raw["bisect"] if isinstance(raw.get("bisect"), dict) else {}
    return TrackerEndpoint(
        name=name,
        host=host,
        port=port,
        secure=bool(raw.get("secure", True)),
        database=database,
        mapping_json=_mapping_json(key, raw.get("mapping")),
        checks_from=str(checks.get("from") or "").strip(),
        checks_repo=str(checks.get("repo") or "").strip(),
        code_prefixes=tuple(
            str(p).strip() for p in (bisect.get("code_prefixes") or []) if str(p).strip()
        ),
        column_renames=_column_renames(key, raw.get("columns")),
        org=org,
        key=key,
    )


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _column_renames(key: str, raw: Any) -> tuple[tuple[str, str, str], ...]:
    """A source entry's `columns` — {table: {contract column: live column}} — as
    sorted triples. Only plain identifiers are kept: the live name lands in SQL."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        _warn_once(f"columns:{key}", f"tracker source {key!r}: `columns` is not an object")
        return ()
    out: list[tuple[str, str, str]] = []
    for table, renames in raw.items():
        for col, live in (renames or {}).items() if isinstance(renames, dict) else ():
            triple = (str(table), str(col), str(live))
            if all(_IDENT_RE.match(x) for x in triple):
                out.append(triple)
            else:
                _warn_once(
                    f"columns:{key}:{table}.{col}",
                    f"tracker source {key!r}: column rename {table}.{col} → {live!r} "
                    "is not a plain identifier; ignored",
                )
    return tuple(sorted(out))


def _mapping_json(key: str, raw: Any) -> str:
    """A source entry's `mapping` (an object, or its JSON text) as canonical
    JSON; '' for none. One that does not parse is kept as given — the
    contract check then fails it with the parse error, visibly, rather than
    this map silently reading the tracker as views."""
    if raw in (None, "", {}):
        return ""
    from server.tracker.domain import mapping

    try:
        parsed = mapping.parse(raw)
    except Exception as e:  # noqa: BLE001 — kept as given; the contract check fails it visibly
        _warn_once(f"mapping:{key}", f"tracker source {key!r}: mapping does not parse: {e}")
        return raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True)
    return parsed.to_json() if parsed is not None else ""


def _entry_from_json(org: str, ns: str, source: str, raw: dict[str, Any]) -> NamespaceEntry:
    repos = tuple(sorted({str(r).strip() for r in raw.get("repos") or [] if str(r).strip()}))
    restricted = bool(raw.get("restricted", False))
    return NamespaceEntry(
        org=org,
        namespace=ns,
        source=source,
        repos=repos,
        restricted=restricted,
        audience=_audience_of(org, ns, raw.get("audience"), restricted),
    )


def _audience_of(org: str, ns: str, raw: Any, restricted: bool) -> Audience | None:
    """A namespace entry's `audience`, or None: none given, a standard namespace's (it
    reads no restricted row), or one that does not validate, which fails closed. Each
    case but the first is warned once; a refusal names the field, never a value."""
    if raw is None:
        return None
    if not restricted:
        _warn_once(f"audience:{org}/{ns}", f"namespace {ns} is standard; its audience is ignored")
        return None
    try:
        return Audience.model_validate(raw)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "audience"
        _warn_once(
            f"audience:{org}/{ns}",
            f"namespace {ns}: audience is not valid ({where}: {first['msg']}); "
            "the namespace serves nothing",
        )
        return None


def _credential(raw: Any) -> tuple[str, str] | None:
    if isinstance(raw, dict) and str(raw.get("user") or "").strip():
        return str(raw.get("user") or "").strip(), str(raw.get("password") or "")
    return None


# --- the merged map ---------------------------------------------------------------


@dataclass(frozen=True)
class _Map:
    endpoints: dict[str, TrackerEndpoint]  # key -> endpoint, every org's
    entries: dict[tuple[str, str], NamespaceEntry]  # (org, namespace) -> entry
    credentials: dict[str, tuple[str, str]]  # key -> (user, password)
    operator: frozenset[str]  # the keys of the operator's sources
    operator_orgs: frozenset[str]
    # org -> the name it knows a source by -> endpoint
    by_org: dict[str, dict[str, TrackerEndpoint]]
    # org -> namespace -> entry
    entries_by_org: dict[str, dict[str, NamespaceEntry]]


def _build(operator_text: str, credentials_text: str, rows: list[DbSource]) -> _Map:
    """Within an org, the operator's source wins by name over the registry row of the
    same name (the row's namespaces then resolve to the operator key), and the
    operator's entry wins by (org, namespace). Across orgs nothing collides: registry
    keys carry the org."""
    op = _operator(operator_text)
    endpoints: dict[str, TrackerEndpoint] = {}
    for name, raw in op.sources.items():
        ep = _endpoint_from_json(name, name, op.source_org[name], raw)
        if ep is not None:
            endpoints[name] = ep
    credentials = {
        name: cred
        for name, raw in _json_object(credentials_text, "LOOM_TRACKER_CREDENTIALS_JSON").items()
        if (cred := _credential(raw)) is not None
    }
    entries: dict[tuple[str, str], NamespaceEntry] = {}
    registry: dict[tuple[str, str], str] = {}  # (org, name) -> the key its namespaces read
    for s in rows:
        key = registry_key(s.org, s.name)
        if op.source_org.get(s.name) == s.org:
            key = s.name  # the operator's source of this org wins by name
        else:
            raw = {"host": s.host, "port": s.port, "secure": s.secure, "database": s.database}
            ep = _endpoint_from_json(key, s.name, s.org, {**raw, "mapping": s.mapping_json})
            if ep is not None:
                endpoints[key] = ep
            if (cred := _credential({"user": s.user, "password": s.password})) is not None:
                credentials[key] = cred
        registry[(s.org, s.name)] = key
        for ns, spec in s.namespaces.items():
            entries[(s.org, ns)] = _entry_from_json(s.org, ns, key, spec)
    for (org, ns), raw in op.entries.items():
        name = str(raw.get("source") or "").strip()
        if name in op.refused:
            continue  # warned with its source
        if name in op.source_org:
            key = name  # its org is this entry's: a source of two orgs is refused
        elif (org, name) in registry:
            key = registry[(org, name)]
        elif name == DEFAULT_SOURCE:
            key = name
        else:
            _warn_once(
                f"ns:{org}/{ns}",
                f"{_SETTING} namespace {ns!r} of org {org!r} names source {name!r}, which is "
                "not configured; the namespace does not serve",
            )
            continue
        entries[(org, ns)] = _entry_from_json(org, ns, key, raw)
    by_org: dict[str, dict[str, TrackerEndpoint]] = {}
    for ep in endpoints.values():
        if ep.org:
            by_org.setdefault(ep.org, {})[ep.name] = ep
    entries_by_org: dict[str, dict[str, NamespaceEntry]] = {}
    for entry in entries.values():
        entries_by_org.setdefault(entry.org, {})[entry.namespace] = entry
    return _Map(
        endpoints=endpoints,
        entries=entries,
        credentials=credentials,
        operator=frozenset(op.sources),
        operator_orgs=op.orgs,
        by_org=by_org,
        entries_by_org=entries_by_org,
    )


# The map and the inputs it was built from: every tracker request reads it, so it is
# parsed once per change of the two settings or the registry snapshot
_memo: tuple[tuple[Any, ...], _Map] | None = None


def _map() -> _Map:
    global _memo
    stamp = (
        str(settings.tracker_sources_json),
        str(settings.tracker_credentials_json),
        bool(settings.tracker_self_service_enabled),
        _generation,
    )
    memo = _memo
    if memo is None or memo[0] != stamp:
        memo = (stamp, _build(stamp[0], stamp[1], registered()))
        _memo = memo
    return memo[1]


def endpoints() -> dict[str, TrackerEndpoint]:
    """Key → endpoint, every org's: for workers, boot and operator commands."""
    return dict(_map().endpoints)


def endpoint(key: str) -> TrackerEndpoint | None:
    return _map().endpoints.get(key)


def endpoints_for(org: str) -> dict[str, TrackerEndpoint]:
    """One org's sources: the name it knows each by → endpoint."""
    return dict(_map().by_org.get(org, {}))


def key_for(org: str, name: str) -> str | None:
    """The key of the source `org` knows as `name`; None when the org has none of that
    name, which another org's source of the name does not change."""
    ep = _map().by_org.get(org, {}).get(name)
    return ep.key if ep is not None else None


def namespace_entries() -> dict[tuple[str, str], NamespaceEntry]:
    """(org, namespace) → entry, every org's. A namespace may name a source that has no
    endpoint yet (the directory, the boot registry and the bindings know the namespace;
    the client refuses the read) — only a source named nowhere at all is dropped, with
    one error line."""
    return dict(_map().entries)


def namespace_entries_for(org: str) -> dict[str, NamespaceEntry]:
    """One org's namespace → entry."""
    return dict(_map().entries_by_org.get(org, {}))


def namespace_entry(org: str, namespace: str) -> NamespaceEntry | None:
    return _map().entries.get((org, namespace))


def source_origin(key: str) -> str:
    """Where a source's entry comes from: `config` (the operator's JSON), `registry`
    (self-service), or "" when unknown. Within an org the operator's entry wins on a
    name collision, so the org's name then keys the `config` one."""
    m = _map()
    if key in m.operator:
        return "config"
    return "registry" if key in m.endpoints else ""


def credentials_for(key: str) -> tuple[str, str]:
    """(user, password) for a source: an operator source's from
    LOOM_TRACKER_CREDENTIALS_JSON by name, a registry row's from the row. ("", "") when
    none — the client then refuses the read as unconfigured."""
    return _map().credentials.get(key, ("", ""))


def credential_configured(key: str = DEFAULT_SOURCE) -> bool:
    """An endpoint with a host and a database, and a user for it."""
    ep = endpoint(key)
    return ep is not None and ep.configured and bool(credentials_for(key)[0])


def column_renames(key: str) -> dict[str, dict[str, str]]:
    """The source's configured renames, table → {contract column: live column}."""
    ep = endpoint(key)
    out: dict[str, dict[str, str]] = {}
    for table, col, live in ep.column_renames if ep is not None else ():
        out.setdefault(table, {})[col] = live
    return out


def mapping_for(key: str) -> Any:
    """The source's `mapping.SourceMapping`, or None (the views case).
    Raises `mapping.MappingError` for a mapping that does not parse."""
    ep = endpoint(key)
    if ep is None or not ep.mapping_json:
        return None
    from server.tracker.domain import mapping

    return mapping.parse(ep.mapping_json)


def operator_orgs() -> set[str]:
    """The orgs the operator's namespace entries name, without the registry's: a cell's
    configured orgs (`server.core.cell`)."""
    return set(_map().operator_orgs)


def operator_orgs_for(config: Settings) -> set[str]:
    """`operator_orgs` of an explicit configuration, warning about nothing."""
    try:
        data = json.loads(str(config.tracker_sources_json or "").strip() or "{}")
    except ValueError:
        return set()
    return _entry_orgs(data) if isinstance(data, dict) else set()


__all__ = [
    "DEFAULT_SOURCE",
    "SOURCE_NAME_RE",
    "DbSource",
    "NamespaceEntry",
    "TrackerEndpoint",
    "column_renames",
    "credential_configured",
    "credentials_for",
    "endpoint",
    "endpoints",
    "endpoints_for",
    "host_of",
    "key_for",
    "key_name",
    "mapping_for",
    "namespace_entries",
    "namespace_entries_for",
    "namespace_entry",
    "operator_orgs",
    "operator_orgs_for",
    "registry_key",
    "reset_for_tests",
    "source_origin",
]
