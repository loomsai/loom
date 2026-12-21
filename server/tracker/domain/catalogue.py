"""The QA query catalogue: which tracker-source read
answers which question, decided from the question's anchors, not from
free-form SQL.

A tracker record can hold every quality signal of a product — issues, PRs
with diffs, core incidents, support escalations, Slack incident / on-call /
release threads, the cloud instance dump, release-blocker projects, and the
graph that links them. A client (a terminal session, a review agent)
asks loom in prose or hands it an artefact. This module turns that into a
**plan**: the anchors it recognised (numbers with their kind, a version, a
component, a path, a customer, a person, a free-text term, a time window)
and the ordered list of **templates** to run — each a named, bounded,
keyed statement with a fixed shape, an access class (`public`: issues,
PRs, snapshots, releases; `restricted`: incidents, escalations, customers,
Slack, instances), and the citations it yields. The answer always says
what was searched, so a reader can judge relevance and a bot can chain.

Everything here is text → dataclasses; the readers live in
`server/tracker/store/source/`, the executor in `server/tracker/app/router.py`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.settings import settings
from server.tracker.domain.columns import INSTANCE_VERSION, INSTANCES
from server.tracker.domain.contract import SETTING_INPUT, ContractReport, lacking_in
from server.tracker.domain.current import CURRENT, rule_needs

PUBLIC = "public"
RESTRICTED = "restricted"
# The ceiling of a cell's open-issue read (the reader's
# `CELL_LIMIT` in `server/tracker/store/source/items.py`; the largest live cell is 236)
CELL_LIMIT = 300

# --- anchors -------------------------------------------------------------------

_NUM_RE = re.compile(r"(?<![\w.])#?(\d{3,7})(?![\d.]\d)\b")
_INC_RE = re.compile(r"(?i)\bINC[- ]?(\d{3,7})\b")
_VERSION_RE = re.compile(r"(?<![\d.])(\d{2}\.\d{1,2})(?![\d.]\d)")
_PATH_RE = re.compile(r"\b((?:src|tests|programs|base|utils|docs)/[A-Za-z0-9_./-]+)")
_HANDLE_RE = re.compile(r"@\s?([A-Za-z0-9][A-Za-z0-9-]{1,38})")
_QUOTED_RE = re.compile(r"[\"'“‘]([^\"'”’]{3,120})[\"'”’]")
_CAMEL_RE = re.compile(r"\b([A-Z][a-z0-9][a-z]*[A-Z0-9][A-Za-z0-9]*)\b")
_CUSTOMER_RE = re.compile(
    r"(?i)\b(?:customer|org|organisation|organization|account|tenant)\s+(?:named\s+|called\s+)?"
    r"[\"'“]?([A-Z][A-Za-z0-9&_-]*(?:\s+[A-Z][A-Za-z0-9&_-]*){0,3})[\"'”]?"
)
_WINDOW_RE = re.compile(
    r"(?i)\b(?:last|past|previous)\s+(\d{1,3})\s*(day|days|week|weeks|month|months|year|years)\b"
    r"|\b(this week|this month|this year|last week|last month|last year|today|yesterday)\b"
)
_TEST_RE = re.compile(r"\b(\d{4,6}_[a-z][a-z0-9_]{5,}|test_[A-Za-z0-9_]{3,})\b")
# A severity spoken in the question ("open medium bugs in
# MergeTree") narrows the component's open-issue read to that cell of the board
_SEVERITY_RE = re.compile(
    r"(?i)\b(critical|major|medium|minor|low|unrated)(?:[- ]severity)?\b|\bseverity\b"
)

# words that shape the intent; each list is matched case-insensitively as words
_W = {
    "escalation": r"escalation|escalations|escalated|support case|support cases|case\b",
    "incident": (
        r"incident|incidents|crash(?:es|ed)?\b|core[- ]incident|production (?:issue|bug|crash)"
    ),
    "customer": (
        r"customer|customers|tenant|tenants|org\b|orgs\b|account|prioriti[sz]e|who uses"
        r"|who is using|which customers"
    ),
    "risk": r"risk|risky|production risk|blast radius|dangerous|fragile",
    "similar": (
        r"similar|existing issues|already (?:reported|known|exists?)|known (?:issue|bug)"
        r"|issues? (?:mentioning|about|on|for)|any issues?|duplicate"
    ),
    "release": r"release|blocker|blockers|blocking|ready to ship|shippable|readiness|ship\b",
    "changelog": r"changelog|release notes|what shipped|shipped in|what changed|what'?s new",
    "prs": (
        r"\bprs?\b|pull requests?|merged|changes? (?:to|in|touching|under)|changed (?:in|under)"
        r"|touching|commits?\b"
    ),
    "review": r"review(?:ed|s|ing|ers?)?\b",
    "week": r"this week|last week|weekly|my week|team'?s week|what did",
    "gaps": r"untested|test gap|gap ratio|without (?:a )?test|no regression test|test coverage",
    "flaky": r"flaky|flakiness|fails? randomly|unstable test",
    "instances": r"\binstances?\b|\bclusters?\b|services? running|running version|deployed version",
    "slack": r"\bslack\b|\bthreads?\b|\bon-?call\b",
    "backport": r"backport(?:ed|s)?",
    # The bug board — open issues by component and severity
    "board": (
        r"bug board|severity board|(?:kinds?|types?|categories) of (?:open )?(?:bugs?|issues?)"
        r"|(?:bugs?|issues?) by (?:component|severity)|by component and severity"
        r"|(?:bugs?|issues?) breakdown|breakdown of (?:open )?(?:bugs?|issues?)"
    ),
}
_WORDS = {k: re.compile(r"(?i)(?:" + v + r")") for k, v in _W.items()}
_WORDS_ANY = re.compile(r"(?i)(?:" + "|".join(_W.values()) + r")")

_COMPONENT_STOP = frozenset(
    {
        "ClickHouse",
        "GitHub",
        "PullRequest",
        "MergeTreeSettings",
        "SELECT",
        "INSERT",
        "Slack",
        "Loom",
        "QA",
        "PR",
        "PRs",
        "CI",
        "LOGICAL_ERROR",
    }
)
# component names that are ordinary words in a question about anything
_GENERIC_COMPONENT_WORDS = frozenset(
    {
        "core",
        "ops",
        "sql",
        "ci",
        "cli",
        "ddl",
        "ttl",
        "json",
        "settings",
        "functions",
        "formats",
        "logging",
        "documentation",
        "infrastructure",
        "databases",
        "aggregation",
        "compression",
        "replication",
        "distributed",
        "backup",
        "interpreter",
        "protocols",
        "optimizer",
        "mutations",
        "projections",
        "fuzzer",
        "datetime",
        "s3",
        "joins",
        "dictionary",
        "analyzer",
        "smt",
    }
)
_STOP_TERMS = frozenset(
    (
        "the a an and or of to in on for with about from by at as is are was were be "
        "been this that these those what which who whom whose when where why how do does "
        "did any all recent latest last past previous show list find give me my our "
        "their its top open closed new old issue issues bug bugs pr prs pull request "
        "requests incident incidents escalation escalations customer customers release "
        "version component area feature line code week month year day days weeks months "
        "years mention mentioning mentions related exists existing already known similar "
        "have has had there here risk risks production over across channels analytics "
        "provide summarize summary type get run use see can via per not now yet but was "
        "one two set way say ask let big low high many much more most some such than then "
        "too very will would could should may might must did done doing going want need "
        "escalate escalated escalating affected affecting about which report reports "
        "core test tests quarter after before since until during while entries entry notes "
    ).split()
)


@dataclass
class Anchors:
    numbers: list[tuple[int, str]] = field(default_factory=list)  # (number, kind hint)
    versions: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    handles: list[str] = field(default_factory=list)
    customers: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)  # free-text tokens worth a text-index search
    quoted: list[str] = field(default_factory=list)
    severities: list[str] = field(default_factory=list)  # The cell's severities
    days: int = 0  # 0 = the template's default window
    words: set[str] = field(default_factory=set)  # intent words present

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            if k == "words":
                continue
            if v:
                out[k] = sorted(v) if isinstance(v, set) else v
        return out


def _days_of(m: re.Match[str]) -> int:
    if m.group(1):
        n, unit = int(m.group(1)), m.group(2).lower()
        mult = (
            1
            if unit.startswith("day")
            else 7
            if unit.startswith("week")
            else 30
            if unit.startswith("month")
            else 365
        )
        return max(1, min(n * mult, 3650))
    phrase = (m.group(3) or "").lower()
    return {
        "today": 1,
        "yesterday": 2,
        "this week": 7,
        "last week": 14,
        "this month": 30,
        "last month": 60,
        "this year": 365,
        "last year": 730,
    }.get(phrase, 0)


def _severities_of(text: str) -> list[str]:
    """The severity names spoken, lower-case, in rank order, once each."""
    found = {m.group(1).lower() for m in _SEVERITY_RE.finditer(text) if m.group(1)}
    return sorted(found, key=_SEVERITY_ORDER.index)


_SEVERITY_ORDER = ("critical", "major", "medium", "minor", "low", "unrated")


_KIND_WORD_RE = re.compile(
    r"(?i)\b(?:(escalations?|cases?)|(incidents?)|(pull\s+requests?|prs?|merged?|merges)"
    r"|(issues?|bugs?))\b"
)
_KIND_GROUPS = ("escalation", "incident", "pr", "issue")


def _number_kind(text: str, start: int) -> str:
    """The kind a number is spoken of as: the nearest whole kind word before it
    ("problem" is no PR, and in "just in case, is issue 98500 …" it is an issue)."""
    words = list(_KIND_WORD_RE.finditer(text, max(0, start - 40), start))
    return _KIND_GROUPS[words[-1].lastindex - 1] if words and words[-1].lastindex else ""


def extract_anchors(question: str, *, known_components: tuple[str, ...] = ()) -> Anchors:
    q = question or ""
    a = Anchors()
    for m in _INC_RE.finditer(q):
        a.numbers.append((int(m.group(1)), "incident"))
    inc_spans = [m.span() for m in _INC_RE.finditer(q)]
    for m in _NUM_RE.finditer(q):
        if any(s <= m.start() < e for s, e in inc_spans):
            continue
        if _VERSION_RE.match(q, m.start()) or (m.start() > 0 and q[m.start() - 1] == "."):
            continue
        n = int(m.group(1))
        if (n, _number_kind(q, m.start())) not in a.numbers and n >= 100:
            a.numbers.append((n, _number_kind(q, m.start())))
    a.versions = list(dict.fromkeys(_VERSION_RE.findall(q)))
    a.paths = list(dict.fromkeys(p.rstrip(".,;:)") for p in _PATH_RE.findall(q)))
    a.handles = list(dict.fromkeys(_HANDLE_RE.findall(q)))
    a.quoted = list(dict.fromkeys(s.strip() for s in _QUOTED_RE.findall(q)))
    a.tests = list(dict.fromkeys(_TEST_RE.findall(q)))
    for m in _CUSTOMER_RE.finditer(q):
        name = m.group(1).strip(" .")
        if name and name.lower() not in _STOP_TERMS and len(name) >= 2:
            a.customers.append(name)
    a.customers = list(dict.fromkeys(a.customers))
    comps: list[str] = []
    lowered = q.lower()
    for c in known_components:
        # a component that is also an English word ("Core", "Settings", "CI")
        # counts only in its own spelling; a distinctive name in any case
        hay = q if c.lower() in _GENERIC_COMPONENT_WORDS else lowered
        needle = c if c.lower() in _GENERIC_COMPONENT_WORDS else c.lower()
        if c and re.search(r"(?<![A-Za-z0-9_])" + re.escape(needle) + r"(?![A-Za-z0-9_])", hay):
            comps.append(c)
    bots = settings.code_bot_author_names()
    for m in _CAMEL_RE.finditer(q):
        c = m.group(1)
        if (
            c not in _COMPONENT_STOP
            and c.lower() not in bots
            and c not in comps
            and not any(c in p for p in a.paths)
        ):
            comps.append(c)
    a.components = comps[:4]
    wm = _WINDOW_RE.search(q)
    a.days = _days_of(wm) if wm else 0
    a.words = {k for k, rx in _WORDS.items() if rx.search(q)}
    a.severities = _severities_of(q)
    # free-text terms: the remaining specific tokens (identifiers, error words);
    # the routing words, the window phrase and the severities are never search terms
    stripped = _PATH_RE.sub(" ", _QUOTED_RE.sub(" ", q))
    stripped = _WINDOW_RE.sub(" ", stripped)
    stripped = _WORDS_ANY.sub(" ", stripped)
    stripped = _SEVERITY_RE.sub(" ", stripped)
    toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", stripped)
    terms: list[str] = []
    for t in toks:
        low = t.lower()
        if low in _STOP_TERMS or t in a.components or t in a.handles:
            continue
        if any(low == c.lower() for c in a.components):
            continue
        if t not in terms:
            terms.append(t)
    a.terms = terms[:8]
    return a


# --- templates -----------------------------------------------------------------


@dataclass(frozen=True)
class Template:
    """One named read and every input it decides on: the tables and `table.column`s
    without which it answers nothing true. A missing input, or a column served by a
    default, answers `not_provided` naming it; nothing is computed from a default."""

    name: str
    access: str  # public | restricted
    reader: str  # TrackerSource method
    title: str  # section heading
    cites: str  # what a row cites: source_id/url
    # each required
    needs: tuple[str, ...] = ()
    # groups of which one, wholly held, will do
    needs_any: tuple[tuple[str, ...], ...] = ()
    # (step parameter, inputs): needed only when the parameter is set
    needs_when: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # (part, inputs): a part of the answer, left out and named when an input is lacking
    parts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # display columns: a default renders blank and never decides a row, count or verdict
    shows: tuple[str, ...] = ()

    def inputs(self) -> frozenset[str]:
        """Every input the template declares, deciding or shown."""
        return frozenset(
            [
                *self.needs,
                *(n for group in self.needs_any for n in group),
                *(n for _, group in self.needs_when for n in group),
                *(n for _, group in self.parts for n in group),
                *self.shows,
            ]
        )


def current_table(t: Template) -> str | None:
    """The snapshot table whose current rows `t` counts: the one whose rule inputs
    (`current.rule_needs`) it needs. None for a template over no snapshot table, or over
    one only in a part, which says what it counted itself."""
    return next((table for table in CURRENT if set(rule_needs(table)) <= set(t.needs)), None)


def step_needs(t: Template, params: Mapping[str, Any]) -> tuple[str, ...]:
    """`t.needs`, plus the inputs of each `needs_when` whose parameter is set (non-empty),
    each once in declaration order: two parameters may add the same input."""
    extra = (n for param, group in t.needs_when if params.get(param) for n in group)
    return tuple(dict.fromkeys((*t.needs, *extra)))


def parts_lacking(
    t: Template, report: ContractReport | None, *, settings_set: frozenset[str]
) -> dict[str, list[str]]:
    """Each part of `t` whose inputs the source lacks, with those inputs. A part's table
    not known to be there lacks too: the part is left out and named, never read into a
    failure of the whole answer."""
    return {
        part: miss
        for part, inputs in t.parts
        if (miss := lacking_in(report, inputs, unknown_lacks=True, settings_set=settings_set))
    }


def parts_alone_lacking(t: Template, parts: Mapping[str, Sequence[str]]) -> list[str]:
    """What `t` lacks as a whole when its answer is only its parts (no `needs`, each
    `needs_any` group one part's inputs) and every part is in `parts`, the parts the
    source lacks: each part's lacking inputs, once. [] for any other template, or with a
    part held. A table the check left undescribed passes the alternatives but lacks as a
    part, so a source can pass the alternatives and hold no part."""
    if t.needs or not t.parts or any(part not in parts for part, _ in t.parts):
        return []
    if not set(t.needs_any) <= {group for _, group in t.parts}:
        return []
    return list(dict.fromkeys(n for part, _ in t.parts for n in parts[part]))


def readiness(
    report: ContractReport | None, *, settings_set: frozenset[str]
) -> list[dict[str, Any]]:
    """Each template's readiness on a source: `ready`, or `not_provided` with the
    deciding inputs the source lacks; the parts it would leave out and the inputs a
    step parameter would need, each with what is lacking. Without a report every
    template is `unchecked` and lists only its inputs."""
    out: list[dict[str, Any]] = []
    for t in TEMPLATES.values():
        row: dict[str, Any] = {
            "template": t.name,
            "access": t.access,
            "status": "unchecked",
            "inputs": sorted(t.inputs()),
        }
        if report is not None:
            parts = parts_lacking(t, report, settings_set=settings_set)
            lacking = lacking_in(
                report, t.needs, any_of=t.needs_any, settings_set=settings_set
            ) or parts_alone_lacking(t, parts)
            when = {
                param: miss
                for param, group in t.needs_when
                if (miss := lacking_in(report, group, settings_set=settings_set))
            }
            row.update(
                status="not_provided" if lacking else "ready",
                not_provided=lacking,
                parts_not_provided=parts,
                when_not_provided=when,
            )
        out.append(row)
    return out


def _of(table: str, cols: str) -> tuple[str, ...]:
    """`table.col` for each of the space-separated `cols`."""
    return tuple(f"{table}.{c}" for c in cols.split())


_ISSUES, _PRS, _INCIDENTS, _CASES = "github_issues", "github_prs", "core_incidents", "support_cases"
# the instance snapshot table and its version column
_INSTANCES, _VERSION = INSTANCES, INSTANCE_VERSION
_LIFECYCLE, _MENTIONS = "slack_incidents", "rel_instance_mentions"


def _current(table: str, *inputs: str) -> tuple[str, ...]:
    """`inputs`, read over `table`'s current rows, after the inputs its rule decides on
    (`current.rule_needs`), each once."""
    return tuple(dict.fromkeys((*rule_needs(table), *inputs)))


# A snapshot row without its counts reads as zero bugs and no gap: the
# columns both snapshot templates, and the risk reader itself, need
RISK_SNAPSHOT = _current(
    "component_risk_snapshot",
    "component_risk_snapshot.total_bugs",
    "component_risk_snapshot.gap_ratio",
)
# The inputs that read the incident a context names: its table, and the repository
# whose numbers name it
INCIDENT_HEAD = (_INCIDENTS, SETTING_INPUT + "incident")
# The incident's recorded root cause: the three columns that make it one, and those
# shown beside them
RCA_PART = _of(_INCIDENTS, "rca_confidence rca_caused_by_prs rca_fix_prs")
RCA_SHOWN = _of(
    _INCIDENTS,
    "rca_backport_pending rca_affected_versions rca_same_root_cause rca_duplicates_of rca_notes",
)
_MENTIONS_SHOWN = _of(_MENTIONS, "spoken_name mention_count")
# A customer's three parts; the template needs one of them whole
_CUSTOMER_PARTS = (
    ("escalations", (_CASES, *_of(_CASES, "org_name created_at"))),
    ("instances", _current(_INSTANCES, *_of(_INSTANCES, "org_name state"))),
    ("incidents", (_LIFECYCLE, *_of(_LIFECYCLE, "affected_orgs created_at"))),
)
# The snapshot's columns a risk row shows beside its counts
_RISK_SHOWN = _of(
    "component_risk_snapshot",
    "risk_score trend_delta open_bugs critical_bugs core_incident_count support_case_count "
    "reviewer_no_test_count",
)


TEMPLATES: dict[str, Template] = {
    t.name: t
    for t in (
        Template(
            "escalation_context",
            RESTRICTED,
            "escalation_context",
            "Escalation, its graph and the instances it names",
            "support case, linked docs",
            needs=(_CASES, SETTING_INPUT + "escalation"),
            parts=(("instances", (_MENTIONS,)),),
            shows=(
                *_of(_CASES, "url body severity_level primary_component created_at closed_at"),
                *_MENTIONS_SHOWN,
            ),
        ),
        Template(
            "incident_context",
            RESTRICTED,
            "incident_context",
            "Incident, its lifecycle and the PRs that fix it",
            "incident, linked PRs",
            needs_any=(INCIDENT_HEAD, (_LIFECYCLE,)),
            # the root cause and the instances are read with the incident, and need it
            parts=(
                ("rca", (*INCIDENT_HEAD, *RCA_PART)),
                ("lifecycle", (_LIFECYCLE,)),
                ("instances", (*INCIDENT_HEAD, _MENTIONS)),
            ),
            shows=(
                *_of(_INCIDENTS, "url closed_at"),
                *RCA_SHOWN,
                *_of(
                    _LIFECYCLE,
                    "channel_name title status lifecycle_state urgency created_at resolved_at "
                    "mttr_seconds affected_orgs affected_instances rca_status url",
                ),
                *_MENTIONS_SHOWN,
            ),
        ),
        Template(
            "customer_state",
            RESTRICTED,
            "customer_state",
            "Customer: escalations, instances, incidents",
            "support cases, instances",
            needs_any=tuple(group for _, group in _CUSTOMER_PARTS),
            parts=_CUSTOMER_PARTS,
            shows=(
                *_of(
                    _CASES,
                    "url severity_level primary_component spoken_name version_affected "
                    "cloud_provider closed_at",
                ),
                *_of(_INSTANCES, f"{_VERSION} tier cloud"),
                *_of(_LIFECYCLE, "title status resolved_at url"),
            ),
        ),
        Template(
            "area_incidents",
            RESTRICTED,
            "incidents_in_area",
            "Core incidents in this area",
            "incidents",
            needs=(_INCIDENTS,),
            needs_when=(
                ("component", _of(_INCIDENTS, "primary_component")),
                ("path_prefix", _of(_INCIDENTS, "top_function")),
                ("untested", _of(_INCIDENTS, "has_test")),
            ),
            shows=_of(_INCIDENTS, "url error_type error_name signal closed_at time_to_fix_days"),
        ),
        Template(
            "area_escalations",
            RESTRICTED,
            "escalations_in_area",
            "Support escalations in this area",
            "support cases",
            needs=(_CASES, f"{_CASES}.created_at"),
            # a component is matched as text too: escalations carry coarse components
            needs_when=(
                ("component", _of(_CASES, "primary_component body")),
                ("term", _of(_CASES, "body")),
            ),
            shows=_of(
                _CASES,
                "url severity severity_level org_name spoken_name cloud_provider cloud_region "
                "cloud_tier version_affected error_name has_test closed_at first_response_days",
            ),
        ),
        Template(
            "customers_in_area",
            RESTRICTED,
            "customers_in_area",
            "Customers who escalated in this area",
            "support cases grouped by customer",
            needs=(_CASES, *_of(_CASES, "org_name created_at severity_level closed_at")),
            needs_when=(
                ("component", _of(_CASES, "primary_component body")),
                ("term", _of(_CASES, "body")),
            ),
            shows=_of(_CASES, "version_affected"),
        ),
        Template(
            "similar_bugs",
            PUBLIC,
            "similar_bugs",
            "Issues (and, restricted, incidents and escalations) that mention this",
            "bugs",
            needs=("qa_bugs", "qa_bugs.body"),
            needs_when=(
                ("component", _of("qa_bugs", "primary_component")),
                ("version", _of("qa_bugs", "affected_versions")),
            ),
            shows=_of(
                "qa_bugs",
                "url severity_level labels has_test reactions_total closed_at error_type "
                "top_function",
            ),
        ),
        Template(
            "area_open_issues",
            PUBLIC,
            "open_issues_by_component",
            "Open issues in this component",
            "issues",
            needs=_of(_ISSUES, "primary_component"),
            needs_when=(("severities", _of(_ISSUES, "severity_level")),),
        ),
        Template(
            "component_risk",
            PUBLIC,
            "component_risk_latest",
            "Component risk snapshot",
            "snapshot",
            needs=RISK_SNAPSHOT,
            shows=(
                *_RISK_SHOWN,
                *_of(
                    "component_risk_snapshot",
                    "bugs_with_test bugs_without_test avg_time_to_fix_days",
                ),
            ),
        ),
        Template(
            "release_blockers",
            PUBLIC,
            "release_blockers_with_fixes",
            "Release blockers and whether their fixes merged",
            "blocker issues, fixing PRs",
            needs=(
                "release_items",
                *_of("release_items", "issue_repo status issue_state"),
            ),
            parts=(("fixes", _of(_PRS, "is_merged")),),
        ),
        Template(
            "changelog",
            PUBLIC,
            "changelog_entries",
            "Changelog entries",
            "PRs",
            needs=_of(_PRS, "is_merged changelog_category minor_version"),
            needs_when=(("term", _of(_PRS, "changelog_entry")),),
        ),
        Template(
            "prs_touching",
            PUBLIC,
            "prs_touching_prefix",
            "Merged PRs touching this path",
            "PRs",
            needs=_of(_PRS, "affected_file_paths is_merged"),
        ),
        Template(
            "person_activity",
            PUBLIC,
            "person_activity",
            "What this person merged, reviewed, opened",
            "PRs, issues",
            needs_any=(_of(_ISSUES, "author"), _of(_PRS, "author")),
            parts=(
                ("merged", _of(_PRS, "author")),
                ("reviewing", _of(_PRS, "reviewers")),
                ("opened_issues", _of(_ISSUES, "author")),
                ("escalated", (_CASES, *_of(_CASES, "author created_at"))),
            ),
            shows=_of(_CASES, "url severity_level org_name closed_at"),
        ),
        Template(
            "test_gaps",
            PUBLIC,
            "test_gap_components",
            "Components by untested-bug ratio",
            "snapshot",
            needs=(*RISK_SNAPSHOT, "component_risk_snapshot.bugs_without_test"),
            shows=_RISK_SHOWN,
        ),
        Template(
            "flaky",
            PUBLIC,
            "flaky_issues_matching",
            "Flaky-test issues naming this test",
            "issues",
            needs=_of(_ISSUES, "is_flaky_test"),
        ),
        Template("item", PUBLIC, "items_by_number", "The issue / PR record", "issue or PR"),
        Template(
            "slack_threads",
            RESTRICTED,
            "slack_threads_matching",
            "Slack incident / on-call / release threads",
            "threads",
            needs=("slack_threads", *_of("slack_threads", "created_at is_bot")),
            needs_when=(("channel", ("slack_threads.channel_name",)),),
            shows=_of("slack_threads", "url reply_count participants severity_level"),
        ),
        Template(
            "version_exposure",
            RESTRICTED,
            "version_exposure",
            "Cloud instances running this release",
            "instance dump",
            needs=_current(_INSTANCES, *_of(_INSTANCES, f"{_VERSION} org_id")),
            parts=(
                ("running", _of(_INSTANCES, "state")),
                ("by_tier", _of(_INSTANCES, "tier cloud state")),
                ("top_orgs", _of(_INSTANCES, "org_name")),
            ),
        ),
        Template(
            "version_limits",
            RESTRICTED,
            "version_limits",
            "Instances pinned below a version, and why",
            "instance dump",
            needs=_current(
                _INSTANCES,
                *_of(_INSTANCES, "has_version_limit version_limit_max version_limit_reason org_id"),
            ),
            shows=_of(_INSTANCES, "org_name"),
        ),
        Template(
            "duplicates",
            PUBLIC,
            "duplicates_of",
            "Duplicates and related issues in the graph",
            "issues",
        ),
        # The bug board the dashboard's Patterns mode draws
        Template(
            "severity_board",
            PUBLIC,
            "open_issue_counts_by_severity",
            "Open issues by component and severity",
            "issues, counted per cell",
            needs=_of(_ISSUES, "primary_component"),
            parts=(
                ("untested", _of(_ISSUES, "has_test")),
                ("flaky", _of(_ISSUES, "is_flaky_test")),
                ("bisected", _of(_ISSUES, "triage_bisect_outcome")),
            ),
        ),
    )
}


def template_names(restricted: bool) -> list[str]:
    """The templates a principal may run through a namespace: the public
    ones, plus the restricted class when the namespace is restricted
    (`tracker.binding` hands this list to the dashboard)."""
    return [t.name for t in TEMPLATES.values() if restricted or t.access == PUBLIC]


@dataclass
class Step:
    template: str
    params: dict[str, Any]
    why: str  # the anchor or word that selected it

    def as_dict(self) -> dict[str, Any]:
        t = TEMPLATES[self.template]
        return {
            "template": self.template,
            "access": t.access,
            "params": self.params,
            "why": self.why,
        }


@dataclass
class Plan:
    intent: str
    anchors: Anchors
    steps: list[Step] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "anchors": self.anchors.as_dict(),
            "steps": [s.as_dict() for s in self.steps],
        }


def plan_from_anchors(
    anchors: dict[str, Any],
    *,
    question: str = "",
    known_components: tuple[str, ...] = (),
    default_limit: int = 10,
) -> Plan:
    """A plan from structured anchors a client already holds — a PR's
    components and paths, an issue's number and frames, a customer, a
    version — merged with whatever the optional prose adds.
    The same rules, so an artefact and a sentence plan alike."""
    a = extract_anchors(question, known_components=known_components) if question else Anchors()
    for n in anchors.get("numbers") or []:
        kind = str(anchors.get("number_kind") or "")
        if isinstance(n, int) and n > 0 and (n, kind) not in a.numbers:
            a.numbers.append((n, kind))
    for key in (
        "versions",
        "components",
        "paths",
        "handles",
        "customers",
        "tests",
        "terms",
        "quoted",
    ):
        for v in anchors.get(key) or []:
            if isinstance(v, str) and v.strip() and v.strip() not in getattr(a, key):
                getattr(a, key).append(v.strip())
    spoken = [str(v).strip().lower() for v in (anchors.get("severities") or []) if str(v).strip()]
    if spoken:
        a.severities = sorted(
            {*a.severities, *(v for v in spoken if v in _SEVERITY_ORDER)}, key=_SEVERITY_ORDER.index
        )
    if int(anchors.get("days") or 0) > 0:
        a.days = max(1, min(int(anchors["days"]), 3650))
    for w in anchors.get("words") or []:
        if str(w) in _W:
            a.words.add(str(w))
    p = Plan(intent="", anchors=a)
    ctx = _Ctx(p, a, a.words, default_limit, question, frozenset(known_components))
    for rule in _RULES:
        if rule(ctx):
            break
    return p


def plan(question: str, *, known_components: tuple[str, ...] = (), default_limit: int = 10) -> Plan:
    """The ordered templates for a question. Deterministic: the first rule
    whose anchors are present wins the intent; every step names why it is
    there. No anchor → an empty plan (the caller abstains, never guesses)."""
    a = extract_anchors(question, known_components=known_components)
    p = Plan(intent="", anchors=a)
    ctx = _Ctx(p, a, a.words, default_limit, question, frozenset(known_components))
    for rule in _RULES:
        if rule(ctx):
            break
    return p


@dataclass
class _Ctx:
    p: Plan
    a: Anchors
    w: set[str]
    lim: int
    question: str
    known: frozenset[str] = frozenset()

    def component_filter(self) -> str:
        """The `primary_component` a read may filter on: only a name the
        source's own vocabulary carries. A CamelCase class in the question
        (`MergeTreeData`) is an anchor for text, not a component value."""
        return next((c for c in self.a.components if c in self.known), "")

    def text_terms(self) -> str:
        """The free text a read searches: the terms plus every CamelCase
        anchor that is not a vocabulary component."""
        extra = [c for c in self.a.components if c not in self.known]
        return " ".join([*extra, *self.a.terms[:4]]).strip()

    def area(self) -> dict[str, Any]:
        """The parameters of an area read: a vocabulary component (or none),
        a path prefix, the text, the window."""
        a = self.a
        return {
            "component": self.component_filter(),
            "path_prefix": a.paths[0] if a.paths else "",
            "term": a.quoted[0] if a.quoted else self.text_terms(),
            "days": a.days or 90,
        }

    def add(self, template: str, why: str, **params: Any) -> None:
        self.p.steps.append(Step(template, {**params, "limit": self.lim}, why))

    def add_open_issues(self, component: str) -> None:
        """The component's open issues; with severities spoken, the cell of
        the board: `severities` rides along and the limit is
        the cell ceiling, not the request's — the cell's list is the count."""
        if self.a.severities:
            self.p.steps.append(
                Step(
                    "area_open_issues",
                    {
                        "component": component,
                        "severities": list(self.a.severities),
                        "limit": CELL_LIMIT,
                    },
                    f"component named, severity {', '.join(self.a.severities)}",
                )
            )
        else:
            self.add("area_open_issues", "component named", component=component)


def _rule_numbered_doc(c: _Ctx) -> bool:
    """1. a number spoken of as an escalation or an incident."""
    for n, kind in c.a.numbers:
        if kind == "escalation" or ("escalation" in c.w and not kind):
            c.p.intent = c.p.intent or "escalation_context"
            c.add("escalation_context", f"#{n} named as an escalation", number=n)
        elif kind == "incident" or ("incident" in c.w and not kind):
            c.p.intent = c.p.intent or "incident_context"
            c.add("incident_context", f"#{n} named as an incident", number=n)
    return bool(c.p.steps)


_PROPER_RE = re.compile(r"\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})?)\b")


def _rule_customer(c: _Ctx) -> bool:
    """2. a customer."""
    a = c.a
    if (
        not a.customers
        and {"escalation", "instances"} & c.w
        and "customer" not in c.w
        and not (a.numbers or a.components or a.paths or a.handles or a.versions or a.tests)
    ):
        # "Acme escalations and instances": a proper name beside customer-side
        # words and nothing else anchoring — the name is the customer
        for m in _PROPER_RE.finditer(c.question):
            name = m.group(1)
            if name.lower() not in _STOP_TERMS and not _WORDS_ANY.search(name):
                a.customers.append(name)
                break
    if not a.customers:
        return False
    c.p.intent = "customer_state"
    for cust in c.a.customers[:2]:
        c.add("customer_state", f"customer {cust!r}", org_name=cust, days=c.a.days or 365)
    return True


def _rule_release(c: _Ctx) -> bool:
    """3. a release version with release or changelog words."""
    if not (c.a.versions and ("release" in c.w or "changelog" in c.w)):
        return False
    v = c.a.versions[0]
    if "changelog" in c.w:
        c.p.intent = "changelog"
        # the narrowing text: a quote, else the components and terms ("for Parquet")
        term = (
            c.a.quoted[0]
            if c.a.quoted
            else " ".join(
                [*[x for x in c.a.components[:2] if x in c.known], *c.text_terms().split()[:3]]
            )
        )
        c.add("changelog", f"version {v} with changelog words", version=v, term=term)
    else:
        c.p.intent = "release_readiness"
        c.add("release_blockers", f"version {v} with release words", version=v)
    return True


def _rule_person(c: _Ctx) -> bool:
    """4. a person and activity words or a window."""
    if not (c.a.handles and ({"week", "prs", "review", "escalation"} & c.w or c.a.days)):
        return False
    c.p.intent = "person_activity"
    for h in c.a.handles[:2]:
        c.add("person_activity", f"@{h} with activity words", login=h, days=c.a.days or 7)
    return True


def _rule_version_exposure(c: _Ctx) -> bool:
    """3b. a release version with instance / exposure words: who runs it."""
    if not (c.a.versions and ("instances" in c.w or "customer" in c.w)):
        return False
    v = c.a.versions[0]
    c.p.intent = "version_exposure"
    c.add("version_exposure", f"version {v} with instance / customer words", version=v)
    if "backport" in c.w or "release" in c.w:
        c.add("version_limits", "version words: instances capped below it", version=v)
    return True


# `incident channels`, `the oncall channel`, `release-26-3`: a channel prefix
_CHANNEL_WORDS = (
    r"incident|oncall|on-call|release|proj|qa|support|dev|data|control|cloud|product|docs"
)
_CHANNEL_RE = re.compile(
    r"\b(" + _CHANNEL_WORDS + r")[\w-]*\s+channels?\b|\b(" + _CHANNEL_WORDS + r")-[\w-]+"
)


def _rule_slack(c: _Ctx) -> bool:
    """3c. Slack words with a term, component or channel."""
    if "slack" not in c.w or not (c.a.terms or c.a.components or c.a.quoted):
        return False
    c.p.intent = "slack_threads"
    term = c.a.quoted[0] if c.a.quoted else " ".join([*c.a.components[:1], *c.a.terms[:3]])
    m = _CHANNEL_RE.search(c.question.lower())
    channel = (m.group(1) or m.group(2)) if m else ""
    c.add(
        "slack_threads", "slack words with a term", term=term, channel=channel, days=c.a.days or 90
    )
    return True


def _rule_duplicates(c: _Ctx) -> bool:
    """3d. duplicate words with an issue number."""
    plain = [n for n, kind in c.a.numbers if kind in ("", "issue")]
    if not (plain and "similar" in c.w and "duplicate" in c.question.lower()):
        return False
    c.p.intent = "duplicates"
    c.add("duplicates", f"duplicate words with #{plain[0]}", number=plain[0])
    return True


def _rule_gaps(c: _Ctx) -> bool:
    """5. test gaps without an area."""
    if not ("gaps" in c.w and not c.a.components and not c.a.paths):
        return False
    c.p.intent = "test_gaps"
    c.add("test_gaps", "test-gap words without an area", days=c.a.days or 365)
    return True


def _rule_board(c: _Ctx) -> bool:
    """5b. bug-board words: open issues counted per component
    and severity — the whole board, or the vocabulary components named."""
    if "board" not in c.w:
        return False
    c.p.intent = "severity_board"
    known = [x for x in c.a.components if x in c.known][:3]
    why = "bug-board words" + (f" with component {', '.join(known)}" if known else "")
    # no `limit`: the board is every cell (≤ 2000), never the first ten
    c.p.steps.append(Step("severity_board", {"components": known, "days": c.a.days}, why))
    return True


def _rule_flaky(c: _Ctx) -> bool:
    """6. a flaky test."""
    if not (c.a.tests and ("flaky" in c.w or len(c.question.split()) <= 8)):
        return False
    c.p.intent = "flaky"
    c.add("flaky", f"test {c.a.tests[0]}", test_name=c.a.tests[0])
    return True


_BUG_WORDS = frozenset(
    {
        "leak",
        "crash",
        "segfault",
        "deadlock",
        "timeout",
        "exception",
        "error",
        "corruption",
        "hang",
        "oom",
        "regression",
        "bug",
        "sigsegv",
        "sigabrt",
    }
)
_BUG_RE = re.compile(r"(?i)\b(?:" + "|".join(sorted(_BUG_WORDS)) + r")s?\b")


_NARROWING = frozenset({"incident", "escalation", "risk", "customer"})


def _rule_area(c: _Ctx) -> bool:
    """7. an area — component or path: what the words ask for, else the risk picture."""
    a, w = c.a, c.w
    if not (a.components or a.paths):
        if "customer" in w and a.terms and not ({"incident", "risk"} & w):
            # "which customers escalated about Iceberg": the area is a term
            area = c.area()
            c.p.intent = "customers_in_area"
            c.add("customers_in_area", "customer words with a term", **area)
            c.add("area_escalations", "customer words with a term", **area)
            return True
        return False
    area = c.area()
    if "prs" in w and a.paths and not (_NARROWING & w):
        c.p.intent = "prs_touching"
        c.add(
            "prs_touching",
            f"PR words with path {a.paths[0]}",
            path_prefix=a.paths[0],
            days=a.days or 30,
        )
        return True
    similar = dict(
        text=a.quoted[0] if a.quoted else c.text_terms(),
        component=c.component_filter(),
        version=a.versions[0] if a.versions else "",
        days=a.days or 730,
    )
    # "open medium bugs in MergeTree": a severity beside a bare bug word and
    # no text to search is the board's cell, not a similar-bugs search
    bugish = _BUG_RE.search(c.question) is not None and not (a.severities and not similar["text"])
    if ("similar" in w or a.quoted or bugish) and not (_NARROWING & w):
        c.p.intent = "similar_bugs"
        c.add("similar_bugs", "issue words with an area", **similar)
        if c.component_filter():
            c.add_open_issues(c.component_filter())
        return True
    c.p.intent = "customers_in_area" if "customer" in w else "area_risk"
    risk = c.p.intent == "area_risk"
    if "customer" in w:
        c.add("customers_in_area", "customer words with an area", **area)
    if {"incident", "risk"} & w or risk:
        c.add("area_incidents", "incident / risk words with an area", untested="gaps" in w, **area)
    if {"escalation", "risk", "customer"} & w or risk:
        c.add("area_escalations", "escalation / risk words with an area", **area)
    known = [x for x in a.components if x in c.known][:3]
    if risk and known:
        c.add("component_risk", "component named", components=known)
        c.add_open_issues(known[0])
    if "similar" in w or a.quoted:
        c.add("similar_bugs", "issue words with an area", **similar)
    return True


def _rule_free_text(c: _Ctx) -> bool:
    """8. quoted text, or terms that read like a bug report."""
    a, w = c.a, c.w
    bugish = bool(a.terms) and _BUG_RE.search(c.question) is not None
    if not (a.quoted or ("similar" in w and a.terms) or bugish):
        return False
    c.p.intent = "similar_bugs"
    c.add(
        "similar_bugs",
        "quoted text or bug words",
        text=(a.quoted[0] if a.quoted else " ".join(a.terms[:5])),
        component="",
        version=a.versions[0] if a.versions else "",
        days=a.days or 730,
    )
    return True


def _rule_item(c: _Ctx) -> bool:
    """9. bare issue / PR numbers → the record."""
    plain = [n for n, kind in c.a.numbers if kind in ("", "issue", "pr")]
    if not plain:
        return False
    c.p.intent = "item"
    c.add("item", "issue / PR numbers", numbers=plain[:10])
    return True


_RULES = (
    _rule_numbered_doc,
    _rule_customer,
    _rule_version_exposure,
    _rule_release,
    _rule_slack,
    _rule_duplicates,
    _rule_person,
    _rule_gaps,
    _rule_board,
    _rule_flaky,
    _rule_area,
    _rule_free_text,
    _rule_item,
)


__all__ = [
    "INCIDENT_HEAD",
    "PUBLIC",
    "RCA_PART",
    "RCA_SHOWN",
    "RESTRICTED",
    "RISK_SNAPSHOT",
    "SETTING_INPUT",
    "TEMPLATES",
    "Anchors",
    "Plan",
    "Step",
    "Template",
    "current_table",
    "extract_anchors",
    "parts_alone_lacking",
    "parts_lacking",
    "plan",
    "readiness",
    "step_needs",
    "template_names",
]
