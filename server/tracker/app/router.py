"""The QA answer router: run a catalogue plan against one
tracker namespace and return sections a reader or a bot can use — each with the
template that produced it, the parameters it ran with, its rows, and its
citations — plus the plan itself, so the answer always says what was
searched.

A template whose access class the namespace cannot serve (a restricted
read through a standard namespace) is reported as `restricted_required`,
not silently skipped: the client learns that the answer exists behind the
restricted namespace. A template whose table or deciding column the source
does not hold (`catalogue.Template.needs`, `needs_any` and `needs_when`, or a
reader's `NotProvided`) is `not_provided`, unread: a default would answer it as
"nothing exists". A part of an answer the source cannot provide is left out
and named under `parts_not_provided`. A template the source could not read is
`tracker_unavailable`. Absence of rows is `empty` — unknown, never "nothing
exists".
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from server.tracker.app import source as tsource
from server.tracker.domain import catalogue as cat
from server.tracker.domain.current import counted_text
from server.tracker.domain.errors import NotProvided, TrackerUnavailable
from server.tracker.store.source import TrackerSource

logger = logging.getLogger("loom.tracker.router")

_KNOWN_COMPONENTS: tuple[str, ...] = (
    # The tracker source's own `primary_component` vocabulary, most frequent first
    # (read from the live source); a question names one of these and the route is set.
    # "Core" is left out: "core incidents" is the source's own name for a table
    "DataPlane",
    "Fuzzer",
    "ControlPlane",
    "Analyzer",
    "ClickPipes",
    "Ops",
    "MergeTree",
    "Joins",
    "Functions",
    "Documentation",
    "Infrastructure",
    "Formats",
    "DataLake",
    "Optimizer",
    "Mutations",
    "S3",
    "Distributed",
    "Backup",
    "SMT",
    "QueryExecution",
    "RBAC",
    "Keeper",
    "AggregateFunctions",
    "BuildSystem",
    "DataTypes",
    "MessageQueues",
    "Dictionary",
    "Interpreter",
    "ParallelReplicas",
    "Replication",
    "Protocols",
    "SkipIndex",
    "DateTime",
    "SQL",
    "Databases",
    "Projections",
    "MaterializedView",
    "DDL",
    "SystemTables",
    "SharedCatalog",
    "JSON",
    "CI",
    "TTL",
    "FullTextSearch",
    "CLI",
    "MultiDisk",
    "ForeignDB",
    "PeerDB",
    "TableFunctions",
    "Logging",
    "Aggregation",
    "Compression",
    "PostgreSQL",
    "Settings",
    "FilesystemCache",
    "S3Queue",
    "DistributedCache",
    "RefreshableMV",
)


@dataclass
class Section:
    template: str
    title: str
    access: str
    params: dict[str, Any]
    why: str
    # served | empty | restricted_required | not_provided | tracker_unavailable
    status: str = "served"
    rows: Any = None
    cites: str = ""
    ms: float = 0.0  # wall time of the read; 0 when nothing was read
    # not_provided: what the read needs and does not have
    lacking: list[str] = field(default_factory=list)
    # part → its inputs the source lacks: the parts the answer leaves out
    parts_not_provided: dict[str, list[str]] = field(default_factory=dict)
    # empty, over a snapshot table's current rows: what the read counted, which a served
    # section's rows say themselves
    counted: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "template": self.template,
            "title": self.title,
            "access": self.access,
            "params": {k: v for k, v in self.params.items() if v not in ("", None, [], 0, False)},
            "why": self.why,
            "status": self.status,
            "cites": self.cites,
            "ms": self.ms,
        }
        if self.status == "served":
            out["rows"] = self.rows
        elif self.status == "not_provided":
            out["lacking"] = list(self.lacking)
        if self.parts_not_provided:
            out["parts_not_provided"] = {k: list(v) for k, v in self.parts_not_provided.items()}
        if self.counted:
            out["counted"] = dict(self.counted)
        return out


@dataclass
class TrackerAnswer:
    intent: str
    anchors: dict[str, Any]
    sections: list[Section] = field(default_factory=list)
    namespace: str = ""
    restricted: bool = False

    @property
    def served(self) -> list[Section]:
        return [s for s in self.sections if s.status == "served"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "anchors": self.anchors,
            "namespace": self.namespace,
            "restricted": self.restricted,
            "sections": [s.as_dict() for s in self.sections],
            "searched": [searched(s) for s in self.sections],
        }


def searched(s: Section) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in s.params.items() if v not in ("", None, [], 0, False))
    return f"{s.template}({args})"


def make_plan(question: str, *, limit: int = 10) -> cat.Plan:
    return cat.plan(question, known_components=_KNOWN_COMPONENTS, default_limit=limit)


def _empty(rows: Any) -> bool:
    if rows is None:
        return True
    if isinstance(rows, dict):
        return not any(v for v in rows.values() if v not in ("", None, [], {}, 0))
    return len(rows) == 0


async def _run_step(
    source: TrackerSource, org: str, ns: str, step: cat.Step, restricted: bool
) -> Section:
    t = cat.TEMPLATES[step.template]
    sec = Section(
        template=t.name,
        title=_title(t, step.params),
        access=t.access,
        params=dict(step.params),
        why=step.why,
        cites=t.cites,
    )
    if t.access == cat.RESTRICTED and not restricted:
        sec.status = "restricted_required"
        _record(sec, 0.0, restricted)
        return sec
    started = time.monotonic()
    needs = cat.step_needs(t, step.params)
    try:
        lacking = await source.lacking(needs, any_of=t.needs_any) if (needs or t.needs_any) else []
        rows = None if lacking else await _call_reader(source, org, ns, t, step)
    except NotProvided as e:  # a reader whose own reads the source cannot serve
        lacking, rows = e.lacking, None
    except TrackerUnavailable as e:
        logger.info("tracker.answer %s unavailable: %s", t.name, e)
        sec.status = "tracker_unavailable"
        sec.ms = round((time.monotonic() - started) * 1000.0, 1)
        _record(sec, sec.ms, restricted)
        return sec
    except TypeError as e:  # a template / reader signature mismatch is a bug, not an answer
        logger.warning("tracker.answer %s: bad call (%s)", t.name, e)
        sec.status = "tracker_unavailable"
        sec.ms = round((time.monotonic() - started) * 1000.0, 1)
        _record(sec, sec.ms, restricted)
        return sec
    if lacking:
        logger.info("tracker.answer %s not provided: %s", t.name, ", ".join(lacking))
        sec.status, sec.lacking = "not_provided", list(lacking)
        _record(sec, 0.0, restricted)
        _record_not_provided(t.name, "")
        return sec
    rows, sec.parts_not_provided = _parts_of(rows)
    for part in sec.parts_not_provided:
        _record_not_provided(t.name, part)
    sec.rows = _jsonable(rows)
    sec.status = "empty" if _empty(rows) else "served"
    if sec.status == "empty" and (table := cat.current_table(t)):
        sec.counted = source.counted(table)
    sec.ms = round((time.monotonic() - started) * 1000.0, 1)
    _record(sec, sec.ms, restricted)
    return sec


def _parts_of(rows: Any) -> tuple[Any, dict[str, list[str]]]:
    """A reader's answer and the parts it left out (`not_provided`, part → the inputs
    the source lacks). A reader of rows that leaves a part out returns its rows under
    `rows` beside them."""
    if not isinstance(rows, dict) or "not_provided" not in rows:
        return rows, {}
    rest = dict(rows)
    parts = {k: list(v) for k, v in rest.pop("not_provided").items()}
    return (rest["rows"] if rest.keys() == {"rows"} else rest), parts


def _title(t: cat.Template, params: dict[str, Any]) -> str:
    """The section's heading: the template's, or for a cell of the board
    the severities and component it lists — "Open medium
    issues in MergeTree"."""
    sevs = [str(x) for x in (params.get("severities") or []) if x]
    if t.name == "area_open_issues" and sevs:
        comp = str(params.get("component") or "") or "this component"
        return f"Open {' / '.join(sevs)} issues in {comp}"
    return t.title


_ITEM_KEYS = frozenset(
    {
        "repo",
        "is_pr",
        "state",
        "title",
        "author",
        "primary_component",
        "severity_level",
        "url",
        "opened_at",
        "closed_at",
        "bisect_outcome",
        "reproduces_on",
        "has_test",
        "ci_result",
        "minor_version",
    }
)


async def _call_reader(
    source: TrackerSource, org: str, ns: str, t: cat.Template, step: cat.Step
) -> Any:
    """One template's reader call: the keyed readers take their key
    positionally, the board takes no `limit` (every cell),
    every other template passes its parameters by name."""
    reader = getattr(source, t.reader)
    p = step.params
    lim = p.get("limit", 10)
    if t.name == "item":
        rows = await reader(org, ns, p.get("numbers") or [])
        return [
            {"number": n, **{k: v for k, v in r.items() if k in _ITEM_KEYS}}
            for n, r in sorted(rows.items())
        ]
    if t.name == "flaky":
        return await reader(org, ns, p["test_name"], limit=lim)
    if t.name == "component_risk":
        rows = await reader(org, ns, p.get("components") or [])
        return [  # a component without a current row maps to what was counted alone
            {"component": k, **{kk: _jsonable(vv) for kk, vv in v.items() if kk != "component"}}
            for k, v in rows.items()
            if v.get("snapshot_date")
        ]
    if t.name == "area_open_issues":
        # The board's cell — its severities ride along and the
        # catalogue set the limit to the cell ceiling, not the request's
        sevs = [str(x) for x in (p.get("severities") or []) if x]
        if sevs:
            return await reader(org, ns, p["component"], limit=lim, severities=sevs)
        return await reader(org, ns, p["component"], limit=lim)
    if t.name == "severity_board":
        return await reader(
            org, ns, components=list(p.get("components") or []), days=int(p.get("days") or 0)
        )
    kwargs = {k: v for k, v in p.items() if k != "limit"}
    return await reader(org, ns, limit=lim, **kwargs)


def _record(sec: Section, ms: float, restricted: bool) -> None:
    """One section's outcome to the QA telemetry; never raises."""
    try:
        from server.observability.metrics import record_tracker_section

        record_tracker_section(
            template=sec.template, status=sec.status, ms=ms, restricted=restricted
        )
    except Exception:  # noqa: BLE001 — telemetry is never the answer's problem
        pass


def _record_not_provided(template: str, part: str) -> None:
    """A section (`part` "") or a part of one the source could not provide; the metric
    never raises."""
    from server.observability.metrics import record_tracker_not_provided

    record_tracker_not_provided(template=template, part=part)


def _jsonable(v: Any) -> Any:
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


async def answer(
    question: str,
    *,
    org: str,
    tracker_namespace: str,
    limit: int = 10,
    explain_only: bool = False,
    anchors: dict[str, Any] | None = None,
) -> TrackerAnswer:
    """Plan, then run the plan's steps together against the tracker namespace.
    `anchors` are structured anchors a client already holds
    and merge with the prose; `explain_only` returns the plan with every
    section `planned` and no read."""
    if anchors:
        p = cat.plan_from_anchors(
            anchors, question=question, known_components=_KNOWN_COMPONENTS, default_limit=limit
        )
    else:
        p = make_plan(question, limit=limit)
    out = TrackerAnswer(intent=p.intent, anchors=p.anchors.as_dict(), namespace=tracker_namespace)
    if not p.steps:
        return out
    source = tsource.tracker_source(org, tracker_namespace)
    out.restricted = bool(source.cfg and source.cfg.restricted)
    if explain_only:
        for st in p.steps:
            t = cat.TEMPLATES[st.template]
            out.sections.append(
                Section(
                    template=t.name,
                    title=t.title,
                    access=t.access,
                    params=dict(st.params),
                    why=st.why,
                    status="planned",
                    cites=t.cites,
                )
            )
        return out
    out.sections = list(
        await asyncio.gather(
            *(_run_step(source, org, tracker_namespace, st, out.restricted) for st in p.steps)
        )
    )
    return out


# --- rendering for memory.ask (one line per fact, citations inline) -------------


def _d(v: Any) -> str:
    return str(v or "")[:10]


def _as_of(d: dict[str, Any]) -> str:
    """When the newest current row a read counted was snapshotted, as " at 2026-09-15";
    "" when it counted none, which its count says."""
    return f" at {_d(d['snapshot_at'])}" if d.get("snapshot_at") else ""


def _counted(counted: dict[str, Any] | None) -> str:
    """What a read over a snapshot table's current rows counted ("; counted: ..."); "" for
    any other read."""
    return f"; counted: {counted_text(counted)}" if counted else ""


def render_lines(ans: TrackerAnswer, *, max_rows: int = 5) -> list[str]:
    """Prose lines a record answer can carry: a head per served section and
    up to `max_rows` cited rows; a `restricted_required` section is one line
    naming what exists behind the restricted namespace, a `not_provided` one a
    line naming what it needs and does not have, and each part an answer left
    out a line naming that part and what it needs."""
    lines: list[str] = []
    for s in ans.sections:
        if s.status == "restricted_required":
            lines.append(
                f"{s.title}: available through the restricted tracker namespace only "
                f"(template {s.template})."
            )
            continue
        if s.status == "not_provided":
            lines.append(
                f"{s.title}: not provided, it needs {', '.join(s.lacking)} (template {s.template})."
            )
            continue
        if s.status == "served":
            lines.extend(_served_lines(s, max_rows))
        elif s.counted:  # an empty read over current rows still says what it counted
            lines.append(f"{s.title}: none (searched {s.template}{_counted(s.counted)}).")
        lines.extend(
            f"{s.title}: {part} not provided, it needs {', '.join(inputs)} (template {s.template})."
            for part, inputs in s.parts_not_provided.items()
        )
    return lines


def _served_lines(s: Section, max_rows: int) -> list[str]:
    rows = s.rows
    if isinstance(rows, dict):
        return _render_dict(s, rows, max_rows)
    if s.template == "severity_board":
        return _render_board(s, rows, max_rows)
    # rows read over a snapshot table's current rows say what they counted
    counted = _counted(rows[0].get("counted")) if rows and isinstance(rows[0], dict) else ""
    return [
        f"{s.title} ({len(rows)} shown; searched {s.template}{counted}):",
        *("- " + _row_line(s.template, r) for r in rows[:max_rows]),
    ]


def _row_line(template: str, r: dict[str, Any]) -> str:
    if template in ("area_incidents", "area_escalations", "similar_bugs", "area_open_issues"):
        bits = [str(r.get("source_id") or r.get("number") or "")]
        if r.get("severity") or r.get("severity_level"):
            bits.append(str(r.get("severity") or r.get("severity_level")))
        if r.get("error_type"):
            bits.append(str(r["error_type"]))
        if r.get("org_name"):
            bits.append(f"customer {r['org_name']}")
        state = "open" if r.get("open") or (r.get("state") == "open") else "closed"
        tail = " — no regression test" if r.get("has_test") is False else ""
        if r.get("partial"):
            # a most-tokens match: say how near it is
            tail += f" — partial match, {r.get('matched_tokens')} of {r.get('of_tokens')} terms"
        when = _d(r.get("created_at") or r.get("opened_at"))
        return f"{' · '.join(b for b in bits if b)} ({state}, {when}): {r.get('title', '')}{tail}"
    if template == "customers_in_area":
        return (
            f"{r.get('org_name')}: {r.get('cases')} case(s), {r.get('critical')} critical, "
            f"{r.get('open')} open, last {_d(r.get('last_case'))}; "
            f"e.g. {', '.join(r.get('examples') or [])}"
        )
    if template == "release_blockers":
        head = (
            f"{r.get('source_id')} [{r.get('severity') or 'unrated'}] {r.get('title')} — assignees "
            f"{', '.join(r.get('assignees') or ['none'])}"
        )
        if "merged_fixes" not in r:  # the fixes part was not provided: no claim either way
            return head
        fixes = r["merged_fixes"]
        rel = ", ".join(r.get("fix_releases") or [])
        return f"{head}; " + (
            f"fixed by {', '.join(fixes)} (first release {rel or 'pending'})"
            if fixes
            else f"no merged fix ({len(r.get('open_fixes') or [])} open)"
        )
    if template == "changelog":
        return f"#{r.get('pr_number')} [{r.get('category')}] {r.get('entry') or r.get('title')}"
    if template == "prs_touching":
        return (
            f"#{r.get('pr_number')} ({_d(r.get('merged_at'))}, {r.get('author')}): "
            f"{r.get('title')} — "
            f"{', '.join(r.get('touched') or [])}"
        )
    if template == "test_gaps":
        return (
            f"{r.get('component')}: gap {float(r.get('gap_ratio') or 0):.2f} "
            f"({r.get('bugs_without_test')} of {r.get('total_bugs')} bugs untested), "
            f"risk {float(r.get('risk_score') or 0):.1f}, "
            f"trend {float(r.get('trend_delta') or 0):+.2f}"
        )
    if template == "component_risk":
        return (
            f"{r.get('component')}: {r.get('total_bugs')} bugs, {r.get('open_bugs')} open, "
            f"gap {float(r.get('gap_ratio') or 0):.2f}, risk {float(r.get('risk_score') or 0):.1f}"
        )
    if template == "slack_threads":
        return (
            f"{r.get('channel')} ({_d(r.get('created_at'))}, {r.get('replies')} replies): "
            f"{r.get('title') or r.get('excerpt', '')[:100]}"
        )
    if template == "version_limits":
        return (
            f"cap {r.get('max') or '?'}: {r.get('instances')} instance(s) "
            f"in {r.get('orgs')} org(s){_as_of(r)} — "
            f"{r.get('reason') or 'no reason recorded'}"
        )
    if template == "duplicates":
        return (
            f"{r.get('rel_type')} {r.get('direction')} {r.get('source_id')} "
            f"({'open' if r.get('open') else 'closed'}"
            f"{', ' + r['state_reason'] if r.get('state_reason') else ''}): {r.get('title')}"
        )
    if template == "flaky":
        return f"#{r.get('number')} ({r.get('state')}, {_d(r.get('opened_at'))}): {r.get('title')}"
    if template == "item":
        kind = "PR" if r.get("is_pr") else "issue"
        return f"#{r.get('number')} {kind} ({r.get('state')}): {r.get('title')}"
    return ", ".join(f"{k}={v}" for k, v in list(r.items())[:6])


def _render_board(s: Section, rows: list[dict[str, Any]], max_rows: int) -> list[str]:
    """The bug board as prose: one line per component, the
    cells in severity order, the components with the most open issues
    first — "MergeTree: 1 critical · 27 medium · 206 low; 200 untested"."""
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        c = by.setdefault(
            str(r.get("component") or "(no component)"),
            {"cells": [], "open": 0, "untested": 0, "flaky": 0, "bisected": 0},
        )
        c["cells"].append(f"{int(r.get('open') or 0)} {r.get('severity') or 'unrated'}")
        c["open"] += int(r.get("open") or 0)
        # None: the source does not provide the count, so none is claimed
        for k in ("untested", "flaky", "bisected"):
            if r.get(k) is None:
                c[k] = None
            elif c[k] is not None:
                c[k] += int(r[k])
    total = sum(c["open"] for c in by.values())
    lines = [f"{s.title} ({len(by)} components, {total} open; searched {s.template}):"]
    for name, c in sorted(by.items(), key=lambda kv: (-kv[1]["open"], kv[0]))[:max_rows]:
        tail = [f"{c['untested']} untested"] if c["untested"] is not None else []
        tail += [f"{c[k]} {k}" for k in ("flaky", "bisected") if c[k]]
        lines.append(
            f"- {name}: {' · '.join(c['cells'])}" + (f"; {', '.join(tail)}" if tail else "")
        )
    return lines


# An incident's recorded root cause, after its confidence and notes: each list's label and
# how many of its refs the line names
_RCA_LISTS = (
    ("caused_by_prs", "caused by", 4),
    ("fix_prs", "fixed by", 4),
    ("backport_pending", "backport pending", 6),
    ("affected_versions", "crashed on", 4),
    ("same_root_cause", "same root cause as", 4),
    ("duplicates_of", "duplicate of", 3),
)


def _rca_line(rca: dict[str, Any]) -> str:
    """The root cause's line. Notes the source does not provide are not claimed empty."""
    head = f"root cause ({rca.get('confidence')})"
    if "notes" in rca:
        head += f": {rca['notes'] or 'no notes'}"
    bits = [f"{label} {', '.join(rca[k][:n])}" for k, label, n in _RCA_LISTS if rca.get(k)]
    return "- " + "; ".join([head, *bits])


def _render_dict(s: Section, d: dict[str, Any], max_rows: int) -> list[str]:
    lines: list[str] = []
    if s.template in ("escalation_context", "incident_context"):
        doc = d.get("doc")
        # without the incident the lifecycle row is the whole answer
        lines.append(
            f"{s.title}: {doc.get('source_id')} [{doc.get('severity') or 'unrated'}, "
            f"{doc.get('component') or 'no component'}] {doc.get('title')} "
            f"({'open' if not doc.get('closed_at') else 'closed ' + _d(doc.get('closed_at'))})."
            if doc
            else f"{s.title}:"
        )
        if d.get("rca"):
            # the recorded root cause comes before the graph
            lines.append(_rca_line(d["rca"]))
        life = d.get("lifecycle")
        if life:
            lines.append(
                f"- lifecycle {life.get('incident_id')}: {life.get('status')} / "
                f"{life.get('lifecycle_state')}, urgency {life.get('urgency')}, "
                f"MTTR {int(life.get('mttr_seconds') or 0) // 60} min, "
                f"affected orgs {', '.join(life.get('affected_orgs') or []) or 'none listed'}"
            )
        for link in (d.get("links") or [])[: max_rows * 2]:
            lines.append(
                f"- {link.get('rel_type')} {link.get('direction')} {link.get('kind')} "
                f"{link.get('source_id')}: {link.get('title')}"
            )
        if d.get("instances"):
            lines.append(
                "- instances named: "
                + ", ".join(
                    f"{i.get('spoken_name')} ×{i.get('mentions')}" for i in d["instances"][:6]
                )
            )
        return lines
    if s.template == "customer_state":
        # a part the source does not provide is named on its own line, never counted as none
        said: list[str] = []
        if "escalations" in d:
            said.append(f"{len(d['escalations'])} escalation(s) in the window")
        if "instances" in d:
            inst = d["instances"] or {}
            said.append(
                f"{inst.get('count', 0)} instance(s){_as_of(inst)} ({inst.get('running', 0)} "
                f"running; versions {', '.join(inst.get('versions') or []) or 'n/a'}; "
                f"tiers {', '.join(inst.get('tiers') or []) or 'n/a'}"
                f"{_counted(inst.get('counted'))})"
            )
        if "incidents" in d:
            said.append(f"{len(d['incidents'])} incident(s) affecting them")
        lines.append(f"Customer {d.get('org_name')}: {', '.join(said)}.")
        for r in (d.get("escalations") or [])[:max_rows]:
            lines.append("- " + _row_line("area_escalations", r))
        for r in (d.get("incidents") or [])[:max_rows]:
            lines.append(
                f"- incident {r.get('incident_id')} ({r.get('status')}, "
                f"{_d(r.get('created_at'))}): {r.get('title')}"
            )
        return lines
    if s.template == "version_exposure":
        running = f"({d['running']} running) " if "running" in d else ""
        lines.append(
            f"Release {d.get('version')}: {d.get('instances')} instance(s) {running}"
            f"across {d.get('orgs')} org(s){_as_of(d)}{_counted(d.get('counted'))}."
        )
        for r in (d.get("by_tier") or [])[:max_rows]:
            lines.append(
                f"- {r.get('tier')} / {r.get('cloud')} / {r.get('state')}: {r.get('instances')}"
            )
        for r in (d.get("top_orgs") or [])[:max_rows]:
            lines.append(
                f"- {r.get('org_name')}: {r.get('instances')} instance(s), "
                f"tiers {', '.join(r.get('tiers') or []) or 'n/a'}"
            )
        return lines
    if s.template == "person_activity":
        counted = (
            ("merged", "merged"),
            ("reviewing", "asked to review"),
            ("opened_issues", "issues opened"),
            ("escalated", "escalations"),
        )
        lines.append(
            f"@{d.get('login')} in the last {d.get('days')} days: "
            + ", ".join(f"{len(d[key])} {words}" for key, words in counted if key in d)
            + "."
        )
        for r in (d.get("merged") or [])[:max_rows]:
            lines.append(
                f"- merged #{r.get('pr_number')} ({_d(r.get('merged_at'))}): {r.get('title')}"
                + (" — no test" if r.get("has_test") is False else "")
            )
        for r in (d.get("reviewing") or [])[:max_rows]:
            lines.append(
                f"- reviewing #{r.get('pr_number')} by {r.get('author')} ({r.get('state')}): "
                f"{r.get('title')}"
            )
        return lines
    lines.append(f"{s.title}: " + ", ".join(f"{k}={v}" for k, v in list(d.items())[:8]))
    return lines


__all__ = ["TrackerAnswer", "Section", "answer", "make_plan", "render_lines"]
