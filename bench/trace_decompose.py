"""Split an agent's exported spans into per-cohort token, time and cost components, offline.

Reads OpenTelemetry GenAI spans (an OTLP JSON export, JSONL of exports, or JSONL of flat
spans, each optionally gzipped) and a cohort file, and writes per cohort:

  tokens per question      each call's input split, in prompt order, into tool definitions,
                           system, history, tool results and the input no attribute
                           accounts for, plus output and reasoning; each region is priced
                           at the rate of its cache share (read, written or fresh)
  tool definitions         definitions and tool results by tool class
  calls and turns          calls, turns, tool batches and parallelism
  time to answer           wall time = model time + critical-path tool time + gap, where a
                           parallel batch adds only its slowest call
  time to first evidence   with --citation-map: when the first tool result holding an id
                           the answer cites returned, and the tokens spent until then
  failed or retried reads  with --query-log: failed statements by class, and re-issues
                           with a changed or the same shape
  fallback rate            with --integration-map: per integration and week, the questions
                           that still called a per-system read tool after the cutover
  upstream calls           tool calls by class

Every figure is labelled `exact` (provider usage or a provider count), `estimated` (UTF-8
bytes / 4) or `unavailable` (the spans lack the attribute: the share of calls missing it is
reported, never a silent 0). No Loom server and no credential: `--count-endpoint` is the
only network use, and it sends no auth header.

    PYTHONPATH=$PWD .venv/bin/python bench/trace_decompose.py SPANS... --cohorts FILE \
        [--citation-map FILE] [--query-log FILE] [--integration-map FILE] \
        [--count-endpoint URL] [--out DIR] [--turn-gap-s 300] [--retry-window-s 120]
    PYTHONPATH=$PWD .venv/bin/python bench/trace_decompose.py --selftest

Writes components.json, components.md (also printed) and questions.jsonl to --out. Exit
codes: 0 ok; 2 a setup error, one line naming the file and the field; 3 a cohort whose
components differ from its calls' usage by more than 0.5%, after the outputs are written.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import functools
import gzip
import hashlib
import io
import json
import re
import statistics
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from types import MappingProxyType
from typing import IO, Any, Final, Literal, NamedTuple, get_args

import httpx

from server.observability.cost_accumulator import (
    TokenRates,
    is_priced_for,
    token_rates_per_1k,
    turn_cost_usd,
)

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "spans"
DEFAULT_OUT = HERE / "out" / "trace_decompose"

Label = Literal["exact", "estimated", "unavailable"]
ToolClass = Literal["loom_read", "loom_write", "consumer_read", "consumer_write", "other"]
TOOL_CLASSES: Final[tuple[str, ...]] = get_args(ToolClass)
INDEX_CLASSES: Final = frozenset({"loom_read", "consumer_read"})
COMPONENTS: Final = (
    "definitions",
    "system",
    "history",
    "tool_results",
    "unsplit_input",
    "output",
    "reasoning",
)
REGIONS: Final = COMPONENTS[:4]  # the prompt regions a span's attributes size
INPUT_COMPONENTS: Final = COMPONENTS[:5]
SUM_TOLERANCE: Final = 0.005  # the components of a call sum to its usage within 0.5%
EXIT_OK, EXIT_SETUP, EXIT_SUM = 0, 2, 3
UNASSIGNED: Final = "unassigned"
MAX_ENTRIES: Final = 64  # cohort rules in a cohort file, integrations in a map
COUNT_TIMEOUT_S: Final = 10.0
NAME_RE: Final = re.compile(r"[a-z0-9_-]{1,40}")
SPAN_SUFFIXES: Final = (".json", ".jsonl", ".json.gz", ".jsonl.gz")

# Both generations of the GenAI conventions, newest first. A cohort file's
# `attribute_aliases` go before these, per logical key.
ALIASES: Final[Mapping[str, tuple[str, ...]]] = {
    "model": ("gen_ai.response.model", "gen_ai.request.model"),
    "input_tokens": ("gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens"),
    "output_tokens": ("gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens"),
    "cache_read": ("gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_read_input_tokens"),
    "cache_write": (
        "gen_ai.usage.cache_creation.input_tokens",
        "gen_ai.usage.cache_write.input_tokens",
        "gen_ai.usage.cache_creation_input_tokens",
    ),
    "reasoning": ("gen_ai.usage.reasoning.output_tokens",),
    "definitions": ("gen_ai.tool.definitions",),
    "system": ("gen_ai.system_instructions",),
    "messages": ("gen_ai.input.messages",),
    "tool_name": ("gen_ai.tool.name",),
    "tool_call_id": ("gen_ai.tool.call.id",),
    "tool_result": ("gen_ai.tool.call.result",),
}
# A generation names one of these operations, or none and carries usage. A span of any
# other operation counts only toward its question's wall time: an `embeddings` span
# carries usage, and so may an `invoke_agent` span, with the whole run's.
GENERATION_OPS: Final = frozenset({"chat", "text_completion", "generate_content"})
# The older conventions carry each input message as a span event, in prompt order.
MESSAGE_EVENTS: Final[Mapping[str, str]] = {
    "gen_ai.system.message": "system",
    "gen_ai.user.message": "user",
    "gen_ai.assistant.message": "assistant",
    "gen_ai.tool.message": "tool",
}
# A failed statement takes the first class whose pattern matches its error; a cohort
# file's `query_log.error_classes` replaces a class of the same name or adds one after these.
ERROR_CLASSES: Final[Mapping[str, str]] = {
    "unknown_column": r"(?i)unknown (column|identifier)|missing columns|no such column",
    "wrong_join": r"(?i)\bjoin\b.*(ambiguous|not found|unknown)|ambiguous column",
    "syntax": r"(?i)syntax error|parse error|unexpected token",
    "unknown_relation": (
        r"(?i)(table|relation|view) .*(does not exist|doesn't exist|unknown)|unknown table"
    ),
}
QUERY_LOG_COLUMNS: Final = ("ts", "question", "statement", "error")
# The fields each object of the cohort file and the integration map may hold: an unknown
# one is a typo, never a default.
_COHORT_FILE_KEYS: Final = frozenset(
    {
        "version",
        "cohorts",
        "question_attribute",
        "tool_classes",
        "attribute_aliases",
        "input_includes_cache",
        "cache_write_ttl",
        "query_log",
        "prompt_version_attribute",
        "live_query_tools",
    }
)
_COHORT_RULE_KEYS: Final = frozenset({"name", "attribute", "equals", "prefix"})
_QUERY_LOG_KEYS: Final = frozenset({"cohort", "columns", "error_classes"})
_INTEGRATION_MAP_KEYS: Final = frozenset({"version", "integrations", "holdback_attribute"})
_INTEGRATION_KEYS: Final = frozenset({"name", "cohorts", "read_tools", "lookup_tools", "cutover"})
_INCLUDES_CACHE: Final[Mapping[str | bool, Literal["auto", "true", "false"]]] = {
    "auto": "auto",
    "true": "true",
    "false": "false",
    True: "true",
    False: "false",
}
_CACHE_WRITE_TTL: Final[Mapping[str | bool, Literal["5m", "1h"]]] = {"5m": "5m", "1h": "1h"}
_NO_CLASSES: Final[Mapping[str, int]] = MappingProxyType({})


class SetupError(Exception):
    """A bad input: main prints its one line, naming the file and the field, and exits 2."""


Bad = Callable[[str, str], SetupError]


# --- inputs --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CohortRule:
    name: str
    attribute: str
    equals: str | None = None
    prefix: str | None = None

    def matches(self, attrs: Mapping[str, Any]) -> bool:
        value = attrs.get(self.attribute)
        if value is None:
            return False
        if self.equals is not None:
            return str(value) == self.equals
        return str(value).startswith(self.prefix or "")


@dataclass(frozen=True, slots=True)
class QueryLogSpec:
    cohort: str
    columns: Mapping[str, str]  # ts, question, statement, error -> the file's keys
    error_classes: Mapping[str, str]  # class -> regex, tried in order


@dataclass(frozen=True, slots=True)
class CohortFile:
    version: int
    cohorts: tuple[CohortRule, ...]
    question_attribute: str = ""  # '' = the trace id is the question
    tool_classes: tuple[tuple[str, ToolClass], ...] = ()  # (fnmatch pattern, class), first wins
    attribute_aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    input_includes_cache: Literal["auto", "true", "false"] = "auto"
    cache_write_ttl: Literal["5m", "1h"] = "5m"
    query_log: QueryLogSpec | None = None
    prompt_version_attribute: str = ""  # '' = not recorded
    live_query_tools: tuple[str, ...] = ()  # fnmatch patterns; () = not counted

    def aliases(self, key: str) -> tuple[str, ...]:
        return self.attribute_aliases.get(key, ()) + ALIASES[key]

    def tool_class(self, name: str) -> str:
        return next(
            (cls for pattern, cls in self.tool_classes if fnmatchcase(name, pattern)), "other"
        )


@dataclass(frozen=True, slots=True)
class Integration:
    name: str
    cohorts: tuple[str, ...]  # its scope: questions of these cohorts
    read_tools: tuple[str, ...]  # fnmatch patterns of the per-system read tools Loom now serves
    lookup_tools: tuple[str, ...] = ()  # patterns of the tools kept for read-before-write lookups
    cutover: datetime | None = None  # questions before it are out of scope; None = all in scope


@dataclass(frozen=True, slots=True)
class IntegrationMap:
    integrations: tuple[Integration, ...]
    holdback_attribute: str = ""  # span attribute marking a held-back question; '' = none


@dataclass(frozen=True, slots=True)
class Cited:
    """One citation map entry: the distinct ids and links a question's answer cites."""

    needles: tuple[str, ...]

    def found_in(self, text: str) -> bool:
        return any(needle in text for needle in self.needles)


def _read_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise SetupError(f"{what} {path}: no such file")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise SetupError(f"{what} {path}: not readable JSON ({e})") from e


def _open_text(path: Path) -> IO[str]:
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open(encoding="utf-8")


def _read_jsonl(path: Path, what: str) -> Iterator[tuple[int, Any]]:
    if not path.is_file():
        raise SetupError(f"{what} {path}: no such file")
    with _open_text(path) as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                yield n, json.loads(line)
            except ValueError as e:
                raise SetupError(f"{what} {path}: line {n} is not JSON ({e})") from e


def _strings(value: Any) -> tuple[str, ...] | None:
    """A JSON list of non-empty strings as a tuple, else None."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        return None
    return tuple(value)


def _text(raw: Mapping[str, Any], key: str, bad: Bad) -> str:
    value = raw.get(key, "")
    if not isinstance(value, str):
        raise bad(key, "must be a string")
    return value


def _choice[T](value: Any, choices: Mapping[str | bool, T]) -> T | None:
    """`value` as one of `choices`, else None. Only a string or a JSON boolean can name
    one: a list is no key, and the numbers 1 and 0 must not pass for true and false."""
    return choices.get(value) if isinstance(value, str | bool) else None


def _known_keys(
    raw: Mapping[str, Any], known: frozenset[str], where: str, kind: str, bad: Bad
) -> None:
    """Refuses a field of the object at `where` ('' for the document) that `known` lacks."""
    if unknown := sorted(set(raw) - known):
        raise bad(f"{where}.{unknown[0]}" if where else unknown[0], f"is not {kind} field")


def load_cohorts(path: Path) -> CohortFile:
    """The cohort file at `path`; a SetupError names the field at fault."""
    raw = _read_json(path, "cohort file")

    def bad(where: str, problem: str) -> SetupError:
        return SetupError(f"cohort file {path}: {where} {problem}")

    if not isinstance(raw, dict):
        raise bad("document", "is not a JSON object")
    _known_keys(raw, _COHORT_FILE_KEYS, "", "a cohort file", bad)
    if raw.get("version") != 1:
        raise bad("version", "must be 1")
    rules = _cohort_rules(raw.get("cohorts"), bad)
    includes = _choice(raw.get("input_includes_cache", "auto"), _INCLUDES_CACHE)
    if includes is None:
        raise bad("input_includes_cache", "must be auto, true or false")
    ttl = _choice(raw.get("cache_write_ttl", "5m"), _CACHE_WRITE_TTL)
    if ttl is None:
        raise bad("cache_write_ttl", "must be 5m or 1h")
    live = _strings(raw.get("live_query_tools", []))
    if live is None:
        raise bad("live_query_tools", "must list tool name patterns")
    return CohortFile(
        version=1,
        cohorts=rules,
        question_attribute=_text(raw, "question_attribute", bad),
        tool_classes=_tool_classes(raw.get("tool_classes", []), bad),
        attribute_aliases=_attribute_aliases(raw.get("attribute_aliases", {}), bad),
        input_includes_cache=includes,
        cache_write_ttl=ttl,
        query_log=_query_log_spec(raw.get("query_log"), {r.name for r in rules}, bad),
        prompt_version_attribute=_text(raw, "prompt_version_attribute", bad),
        live_query_tools=live,
    )


def _cohort_rules(raw: Any, bad: Bad) -> tuple[CohortRule, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRIES:
        raise bad("cohorts", f"must list 1 to {MAX_ENTRIES} rules")
    rules: list[CohortRule] = []
    for i, rule in enumerate(raw):
        where = f"cohorts[{i}]"
        if not isinstance(rule, dict):
            raise bad(where, "is not an object")
        _known_keys(rule, _COHORT_RULE_KEYS, where, "a cohort rule", bad)
        name = rule.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name == UNASSIGNED:
            raise bad(f"{where}.name", f"must match [a-z0-9_-]{{1,40}} and not be {UNASSIGNED}")
        if any(r.name == name for r in rules):
            raise bad(f"{where}.name", f"repeats {name!r}")
        attribute, equals, prefix = rule.get("attribute"), rule.get("equals"), rule.get("prefix")
        if not isinstance(attribute, str) or not attribute:
            raise bad(f"{where}.attribute", "must be a span attribute name")
        if (equals is None) == (prefix is None):
            raise bad(where, "needs exactly one of equals or prefix")
        value = equals if prefix is None else prefix
        if not isinstance(value, str) or not value:
            raise bad(where, "equals or prefix must be a non-empty string")
        rules.append(CohortRule(name, attribute, equals, prefix))
    return tuple(rules)


def _tool_classes(raw: Any, bad: Bad) -> tuple[tuple[str, ToolClass], ...]:
    if not isinstance(raw, list):
        raise bad("tool_classes", "must list [pattern, class] pairs")
    pairs: list[tuple[str, ToolClass]] = []
    for i, pair in enumerate(raw):
        if not (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)):
            raise bad(f"tool_classes[{i}]", "must be a [pattern, class] pair")
        if pair[1] not in TOOL_CLASSES:
            raise bad(
                f"tool_classes[{i}]",
                f"names unknown class {pair[1]!r} (one of {', '.join(TOOL_CLASSES)})",
            )
        pairs.append((pair[0], pair[1]))
    return tuple(pairs)


def _attribute_aliases(raw: Any, bad: Bad) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise bad("attribute_aliases", "is not an object")
    aliases: dict[str, tuple[str, ...]] = {}
    for key, value in raw.items():
        if key not in ALIASES:
            raise bad(f"attribute_aliases.{key}", f"is not one of {', '.join(ALIASES)}")
        names = _strings(value)
        if names is None:
            raise bad(f"attribute_aliases.{key}", "must list attribute names")
        aliases[key] = names
    return aliases


def _query_log_spec(raw: Any, cohorts: set[str], bad: Bad) -> QueryLogSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise bad("query_log", "is not an object")
    _known_keys(raw, _QUERY_LOG_KEYS, "query_log", "a query_log", bad)
    if raw.get("cohort") not in cohorts:
        raise bad("query_log.cohort", f"names no cohort of this file ({raw.get('cohort')!r})")
    columns = raw.get("columns", {})
    if not isinstance(columns, dict) or set(columns) - set(QUERY_LOG_COLUMNS):
        raise bad("query_log.columns", f"may map only {', '.join(QUERY_LOG_COLUMNS)}")
    if not all(isinstance(v, str) and v for v in columns.values()):
        raise bad("query_log.columns", "must map each column to a key name")
    classes = raw.get("error_classes", {})
    if not isinstance(classes, dict):
        raise bad("query_log.error_classes", "is not an object")
    for name, pattern in classes.items():
        try:
            re.compile(pattern)
        except (TypeError, re.error) as e:
            raise bad(f"query_log.error_classes.{name}", f"is not a regex ({e})") from e
    return QueryLogSpec(
        cohort=raw["cohort"],
        columns={key: columns.get(key, key) for key in QUERY_LOG_COLUMNS},
        error_classes={**ERROR_CLASSES, **classes},
    )


def load_integration_map(path: Path, spec: CohortFile) -> IntegrationMap:
    """The integration map at `path`, over the cohorts `spec` defines."""
    raw = _read_json(path, "integration map")

    def bad(where: str, problem: str) -> SetupError:
        return SetupError(f"integration map {path}: {where} {problem}")

    if not isinstance(raw, dict):
        raise bad("document", "is not a JSON object")
    _known_keys(raw, _INTEGRATION_MAP_KEYS, "", "an integration map", bad)
    if raw.get("version") != 1:
        raise bad("version", "must be 1")
    items = raw.get("integrations")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ENTRIES:
        raise bad("integrations", f"must list 1 to {MAX_ENTRIES} integrations")
    defined = {r.name for r in spec.cohorts}
    integrations: list[Integration] = []
    for i, item in enumerate(items):
        where = f"integrations[{i}]"
        if not isinstance(item, dict):
            raise bad(where, "is not an object")
        _known_keys(item, _INTEGRATION_KEYS, where, "an integration", bad)
        name = item.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise bad(f"{where}.name", "must match [a-z0-9_-]{1,40}")
        if any(x.name == name for x in integrations):
            raise bad(f"{where}.name", f"repeats {name!r}")
        cohorts = _strings(item.get("cohorts"))
        if not cohorts:
            raise bad(f"{where}.cohorts", "must list cohorts")
        if unknown := [c for c in cohorts if c not in defined]:
            raise bad(f"{where}.cohorts", f"names a cohort the cohort file lacks ({unknown[0]})")
        read_tools = _strings(item.get("read_tools"))
        if not read_tools:
            raise bad(f"{where}.read_tools", "must list tool name patterns")
        lookup_tools = _strings(item.get("lookup_tools", []))
        if lookup_tools is None:
            raise bad(f"{where}.lookup_tools", "must list tool name patterns")
        cutover = _cutover(item.get("cutover"), f"{where}.cutover", bad)
        integrations.append(Integration(name, cohorts, read_tools, lookup_tools, cutover))
    return IntegrationMap(tuple(integrations), _text(raw, "holdback_attribute", bad))


def _cutover(value: Any, where: str, bad: Bad) -> datetime | None:
    if value is None:
        return None
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError) as e:
        raise bad(where, "is not an ISO 8601 time") from e
    if when.tzinfo is None:
        raise bad(where, "is naive: give its UTC offset")
    return when.astimezone(UTC)


def load_citation_map(path: Path) -> dict[str, Cited]:
    """Question -> the ids and links its answer cites."""
    cited: dict[str, Cited] = {}
    for n, row in _read_jsonl(path, "citation map"):
        if not isinstance(row, dict) or not isinstance(row.get("question"), str):
            raise SetupError(f"citation map {path}: line {n} names no question")
        ids, links = _strings(row.get("cited", [])), _strings(row.get("links", []))
        if ids is None or links is None:
            raise SetupError(f"citation map {path}: line {n} cited and links must list strings")
        cited[row["question"]] = Cited(tuple(dict.fromkeys((*ids, *links))))
    return cited


def load_query_log(path: Path) -> list[dict[str, Any]]:
    rows = []
    for n, row in _read_jsonl(path, "query log"):
        if not isinstance(row, dict):
            raise SetupError(f"query log {path}: line {n} is not an object")
        rows.append(row)
    return rows


# --- span model ----------------------------------------------------------------------


@dataclass(slots=True)
class Message:  # sizes and digests only: no text is kept after parsing
    role: str  # user | assistant | tool (system messages fold into the call's system region)
    est_tokens: int  # ceil(utf8 bytes / 4)
    tool_call_id: str
    tool_name: str
    digest: str  # sha256 of the role, call id and content, for re-sent detection


@dataclass(slots=True)
class Call:  # one generation span
    question: str
    trace_id: str
    start_ns: int
    end_ns: int
    model: str
    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_write: int
    reasoning: int
    usage_exact: bool  # provider usage attributes were present
    definitions_hash: str | None  # None = the definitions attribute is absent
    definitions: tuple[tuple[str, int], ...]  # (tool name, est tokens), in order
    system_tokens: int | None  # None = no system attribute and no system message
    messages: tuple[Message, ...] | None  # None = no message attribute or events
    span_id: str = ""
    system_hash: str | None = None


@dataclass(slots=True)
class ToolSpan:
    question: str
    trace_id: str
    start_ns: int
    end_ns: int
    name: str
    call_id: str
    error: bool
    result_tokens: int
    cites: bool  # the result text holds an id or link the question's answer cites


@dataclass(slots=True)
class QuestionInfo:
    """What the spans of a question showed, generation or not."""

    cohort: str
    trace_ids: list[str]
    start_ns: int
    end_ns: int
    held_back: bool = False
    prompt_versions: dict[str, list[int]] = field(default_factory=dict)  # [first, last]
    rule: int = 0  # index of the first cohort rule a span matched; past the end = none


@dataclass(slots=True)
class SpanSet:
    calls: list[Call]
    tools: list[ToolSpan]
    questions: dict[str, QuestionInfo]
    files: list[Path]
    dropped_questions: int  # questions with no generation span: not agent work


@dataclass(slots=True)
class _Span:
    trace_id: str
    span_id: str
    name: str
    start_ns: int
    end_ns: int
    attrs: dict[str, Any]  # resource attributes under span attributes
    events: list[tuple[str, dict[str, Any]]]
    error: bool


def _any_value(value: Any) -> Any:
    """An OTLP AnyValue as a plain value (intValue travels as a string)."""
    if not isinstance(value, dict):
        return value
    for kind, inner in value.items():
        if kind == "intValue":
            return int(inner)
        if kind == "arrayValue":
            return [_any_value(v) for v in (inner or {}).get("values") or ()]
        if kind == "kvlistValue":
            return _otlp_attrs((inner or {}).get("values"))
        if kind in ("stringValue", "boolValue", "doubleValue", "bytesValue"):
            return inner
    return None


def _otlp_attrs(pairs: Any) -> dict[str, Any]:
    return {
        kv["key"]: _any_value(kv.get("value"))
        for kv in pairs or ()
        if isinstance(kv, dict) and "key" in kv
    }


def _status_error(status: Any) -> bool:
    code = status.get("code", status.get("status_code")) if isinstance(status, dict) else status
    return str(code).upper() in ("2", "ERROR", "STATUS_CODE_ERROR")


def _otlp_spans(doc: Mapping[str, Any]) -> Iterator[_Span]:
    for resource_spans in doc.get("resourceSpans") or ():
        resource = _otlp_attrs((resource_spans.get("resource") or {}).get("attributes"))
        for scope_spans in resource_spans.get("scopeSpans") or ():
            for s in scope_spans.get("spans") or ():
                yield _Span(
                    trace_id=str(s.get("traceId") or ""),
                    span_id=str(s.get("spanId") or ""),
                    name=str(s.get("name") or ""),
                    start_ns=int(s.get("startTimeUnixNano") or 0),
                    end_ns=int(s.get("endTimeUnixNano") or 0),
                    attrs={**resource, **_otlp_attrs(s.get("attributes"))},
                    events=[
                        (str(e.get("name") or ""), _otlp_attrs(e.get("attributes")))
                        for e in s.get("events") or ()
                    ],
                    error=_status_error(s.get("status")),
                )


def _flat_span(record: Mapping[str, Any], where: str) -> _Span:
    resource = record.get("resource") or {}
    resource = resource.get("attributes", resource) if isinstance(resource, dict) else None
    attrs, events = record.get("attributes") or {}, record.get("events") or []
    if not (isinstance(resource, dict) and isinstance(attrs, dict) and isinstance(events, list)):
        raise SetupError(f"spans {where}: resource and attributes must be objects, events a list")
    return _Span(
        trace_id=str(record["trace_id"]),
        span_id=str(record.get("span_id") or ""),
        name=str(record.get("name") or ""),
        start_ns=int(record.get("start_time_unix_nano") or 0),
        end_ns=int(record.get("end_time_unix_nano") or 0),
        attrs={**resource, **attrs},
        events=[
            (str(e.get("name") or ""), dict(e.get("attributes") or {}))
            for e in events
            if isinstance(e, dict)
        ],
        error=_status_error(record.get("status")),
    )


def _record_spans(record: Any, where: str) -> Iterator[_Span]:
    if isinstance(record, dict) and "resourceSpans" in record:
        yield from _otlp_spans(record)
    elif isinstance(record, dict) and "trace_id" in record:
        yield _flat_span(record, where)
    else:
        raise SetupError(f"spans {where}: neither an OTLP export nor a span")


def _file_spans(path: Path) -> Iterator[_Span]:
    try:
        if path.name.removesuffix(".gz").endswith(".jsonl"):
            for n, record in _read_jsonl(path, "spans"):
                yield from _record_spans(record, f"{path}: line {n}")
        else:
            with _open_text(path) as fh:
                record = json.load(fh)
            yield from _record_spans(record, str(path))
    except (OSError, EOFError, ValueError) as e:  # a bad gzip stream, JSON or time
        raise SetupError(f"spans {path}: {e}") from e


def _span_files(paths: Sequence[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = (p for p in path.rglob("*") if p.is_file() and p.name.endswith(SPAN_SUFFIXES))
            files.extend(sorted(found))
        elif not path.is_file():
            raise SetupError(f"spans {path}: no such file")
        elif not path.name.endswith(SPAN_SUFFIXES):
            raise SetupError(f"spans {path}: not a .json or .jsonl file (optionally .gz)")
        else:
            files.append(path)
    return files


# --- text measures (no text outlives them) -------------------------------------------


def _est(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _json_value(value: Any) -> Any:
    """A JSON-encoded attribute (definitions, messages) decoded; anything else as is."""
    if isinstance(value, str) and value.lstrip()[:1] in ("[", "{"):
        with contextlib.suppress(ValueError):
            return json.loads(value)
    return value


def _call_text(name: Any, arguments: Any) -> str:
    """A tool call as one text in both conventions: arguments travel as a JSON string in
    the older and as an object in the newer."""
    return f"{name or ''}({_canonical(_json_value(arguments))})"


def _part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return _canonical(part)
    kind = part.get("type")
    if kind == "tool_call":
        return _call_text(part.get("name"), part.get("arguments"))
    if kind == "tool_call_response":
        return _content_text(part.get("response"))
    if "content" in part and kind in (None, "text", "reasoning"):
        return _content_text(part["content"])
    return _canonical(part)


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(t for t in map(_part_text, value) if t)
    return _canonical(value)


def _event_body(attrs: Mapping[str, Any]) -> Mapping[str, Any]:
    body = _json_value(attrs.get("gen_ai.event.content"))
    return body if isinstance(body, dict) else attrs


def _message_parts(role: str, body: Mapping[str, Any]) -> Iterator[tuple[str, str, str, str]]:
    """(role, text, tool call id, tool name) of each message one input message holds: a
    tool response part is a tool message of its own."""
    parts = body.get("parts")
    if isinstance(parts, list):
        texts, responses = [], 0
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "tool_call_response":
                responses += 1
                yield "tool", _content_text(part.get("response")), str(part.get("id") or ""), ""
            elif text := _part_text(part):
                texts.append(text)
        if texts or not responses:
            yield role, "\n".join(texts), "", ""
        return
    texts = [_content_text(body.get("content"))]
    tool_calls = _json_value(body.get("tool_calls"))
    for call in tool_calls if isinstance(tool_calls, list) else ():
        if isinstance(call, dict):
            function = call.get("function") or call
            texts.append(_call_text(function.get("name"), function.get("arguments")))
    text = "\n".join(t for t in texts if t)
    if role != "tool":
        yield role, text, "", ""
        return
    call_id = str(body.get("tool_call_id") or body.get("id") or "")
    yield role, text, call_id, str(body.get("name") or "")


def _definition_name(definition: Any) -> str:
    if not isinstance(definition, dict):
        return ""
    function = definition.get("function")
    name = definition.get("name") or (function.get("name") if isinstance(function, dict) else "")
    return str(name or "")


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(name, p) for p in patterns)


def _widen(spans: dict[str, list[int]], key: str, first: int, last: int) -> None:
    held = spans.setdefault(key, [first, last])
    held[0], held[1] = min(held[0], first), max(held[1], last)


class DefinitionCounts:
    """Exact token counts of definitions and system blobs from `--count-endpoint`, asked
    once per (kind, hash, model) for the run. Without an endpoint every figure stays an
    estimate. A failed count leaves its figure estimated and adds to `failures`."""

    def __init__(self, endpoint: str | None = None, client: httpx.Client | None = None) -> None:
        self._endpoint = (client, endpoint) if client is not None and endpoint else None
        self._counted: dict[tuple[str, str, str], int | None] = {}
        self.failures = 0

    @property
    def asks(self) -> bool:
        """Whether a count endpoint answers: without one every figure stays an estimate."""
        return self._endpoint is not None

    def count(self, kind: str, digest: str, model: str, content: str) -> None:
        key = (kind, digest, model)
        if self._endpoint is None or key in self._counted:
            return
        self._counted[key] = tokens = self._ask(*self._endpoint, kind, model, content)
        self.failures += tokens is None

    def exact(self, kind: str, digest: str | None, model: str) -> int | None:
        return self._counted.get((kind, digest or "", model))

    @staticmethod
    def _ask(client: httpx.Client, url: str, kind: str, model: str, content: str) -> int | None:
        try:
            reply = client.post(url, json={"model": model, "kind": kind, "content": content})
            reply.raise_for_status()
            body = reply.json()
        except (httpx.HTTPError, ValueError):
            return None
        tokens = body.get("tokens") if isinstance(body, dict) else None
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            return None
        return tokens


class _SpanReader:
    """Turns spans into Calls and ToolSpans as it reads them, keeping sizes and digests
    only: each text is measured, hashed and matched against the citation map, then dropped.

    A span names its question by the cohort file's question attribute. A span without it
    belongs to the question another span of its trace names, else to its trace."""

    def __init__(
        self,
        spec: CohortFile,
        cited: Mapping[str, Cited],
        counts: DefinitionCounts | None,
        holdback_attribute: str,
        trace_question: Mapping[str, str],
    ) -> None:
        self.spec = spec
        self.cited = cited
        self.counts = counts
        self.holdback = holdback_attribute
        self.aliases = {key: spec.aliases(key) for key in ALIASES}
        self.calls: list[Call] = []
        self.tools: list[ToolSpan] = []
        self._seen: dict[tuple[str, str], QuestionInfo] = {}  # (trace, own question or '')
        self._trace_question = dict(trace_question)
        # Interned per trace, so one conversation's call ids never name another's tools.
        self._messages: dict[tuple[str, str, str], Message] = {}  # (trace, digest, name)

    def _get(self, attrs: Mapping[str, Any], key: str) -> Any:
        return next((attrs[a] for a in self.aliases[key] if attrs.get(a) is not None), None)

    def _int(self, attrs: Mapping[str, Any], key: str) -> int | None:
        value = self._get(attrs, key)
        try:
            return None if value is None else int(value)
        except (TypeError, ValueError):
            return None

    def add(self, span: _Span) -> None:
        key = self.spec.question_attribute
        own = str(span.attrs.get(key) or "") if key else span.trace_id
        if own:
            self._trace_question.setdefault(span.trace_id, own)
        self._note(span, own)
        op = span.attrs.get("gen_ai.operation.name")
        if op == "execute_tool":
            self._add_tool(span, own)
        elif op in GENERATION_OPS or (not op and self._has_usage(span.attrs)):
            self._add_call(span, own)
        elif self._get(span.attrs, "tool_name") is not None:
            self._add_tool(span, own)

    def _has_usage(self, attrs: Mapping[str, Any]) -> bool:
        return any(self._get(attrs, k) is not None for k in ("input_tokens", "output_tokens"))

    def _note(self, span: _Span, own: str) -> None:
        rules = self.spec.cohorts
        rule = next((i for i, r in enumerate(rules) if r.matches(span.attrs)), len(rules))
        seen = self._seen.setdefault(
            (span.trace_id, own), QuestionInfo("", [], span.start_ns, span.end_ns, rule=rule)
        )
        seen.start_ns, seen.end_ns = (
            min(seen.start_ns, span.start_ns),
            max(seen.end_ns, span.end_ns),
        )
        seen.rule = min(seen.rule, rule)
        seen.held_back |= bool(self.holdback) and _truthy(span.attrs.get(self.holdback))
        version_key = self.spec.prompt_version_attribute
        if version_key and span.attrs.get(version_key) is not None:
            _widen(seen.prompt_versions, str(span.attrs[version_key]), span.start_ns, span.end_ns)

    def _add_call(self, span: _Span, own: str) -> None:
        attrs = span.attrs
        model = str(self._get(attrs, "model") or "")
        input_tokens, output_tokens = (
            self._int(attrs, "input_tokens"),
            self._int(attrs, "output_tokens"),
        )
        definitions_hash: str | None = None
        definitions: tuple[tuple[str, int], ...] = ()
        if (raw := self._get(attrs, "definitions")) is not None:
            decoded = _json_value(raw)
            items = decoded if isinstance(decoded, list) else [decoded]
            blob = _canonical(items)
            definitions_hash = _sha256(blob)
            definitions = tuple((_definition_name(d), _est(_canonical(d))) for d in items)
            if items and self.counts:
                self.counts.count("definitions", definitions_hash, model, blob)
        messages, system_texts = self._read_messages(span.trace_id, attrs, span.events)
        if (raw := self._get(attrs, "system")) is not None:
            system_texts = [_content_text(_json_value(raw))]
        system_tokens = system_hash = None
        if system_texts:
            system_text = "\n".join(system_texts)
            system_tokens, system_hash = _est(system_text), _sha256(system_text)
            if system_text and self.counts:
                self.counts.count("system", system_hash, model, system_text)
        self.calls.append(
            Call(
                question=own,
                trace_id=span.trace_id,
                start_ns=span.start_ns,
                end_ns=span.end_ns,
                model=model,
                input_tokens=max(0, input_tokens or 0),
                output_tokens=max(0, output_tokens or 0),
                cache_read=max(0, self._int(attrs, "cache_read") or 0),
                cache_write=max(0, self._int(attrs, "cache_write") or 0),
                reasoning=max(0, self._int(attrs, "reasoning") or 0),
                usage_exact=input_tokens is not None or output_tokens is not None,
                definitions_hash=definitions_hash,
                definitions=definitions,
                system_tokens=system_tokens,
                messages=messages,
                span_id=span.span_id,
                system_hash=system_hash,
            )
        )

    def _read_messages(
        self, trace: str, attrs: Mapping[str, Any], events: Sequence[tuple[str, dict[str, Any]]]
    ) -> tuple[tuple[Message, ...] | None, list[str]]:
        """The call's input messages, and the texts of its system messages apart."""
        bodies: list[tuple[str, Mapping[str, Any]]]
        if (raw := self._get(attrs, "messages")) is not None:
            decoded = _json_value(raw)
            if not isinstance(decoded, list):
                return None, []
            bodies = [(str(m.get("role") or ""), m) for m in decoded if isinstance(m, dict)]
        else:
            bodies = [(MESSAGE_EVENTS[n], _event_body(a)) for n, a in events if n in MESSAGE_EVENTS]
            if not bodies:
                return None, []
        messages: list[Message] = []
        system: list[str] = []
        for role, body in bodies:
            for part_role, text, call_id, name in _message_parts(role, body):
                if part_role == "system":
                    system.append(text)
                else:
                    messages.append(self._message(trace, part_role, text, call_id, name))
        return tuple(messages), system

    def _message(self, trace: str, role: str, text: str, call_id: str, name: str) -> Message:
        digest = _sha256(f"{role}\0{call_id}\0{text}")
        message = self._messages.get((trace, digest, name))
        if message is None:
            message = Message(role, _est(text), call_id, name, digest)
            self._messages[(trace, digest, name)] = message
        return message

    def _add_tool(self, span: _Span, own: str) -> None:
        attrs = span.attrs
        result = self._get(attrs, "tool_result")
        if result is None:
            events = (_event_body(a) for n, a in span.events if n == "gen_ai.tool.message")
            result = next((body.get("content") for body in events), None)
        text = _content_text(result)
        # With a citation map every trace's question is known before the first span:
        # read_spans settles them in a first pass.
        entry = self.cited.get(own or self._trace_question.get(span.trace_id, span.trace_id))
        self.tools.append(
            ToolSpan(
                question=own,
                trace_id=span.trace_id,
                start_ns=span.start_ns,
                end_ns=span.end_ns,
                name=str(self._get(attrs, "tool_name") or span.name.removeprefix("execute_tool ")),
                call_id=str(self._get(attrs, "tool_call_id") or ""),
                error=span.error or attrs.get("error.type") is not None,
                result_tokens=_est(text),
                cites=entry is not None and entry.found_in(text),
            )
        )

    def _name_tool_messages(self) -> None:
        """A tool message takes the name of the latest tool span of its question with its
        call id that started by the first call sending it. A framework may number calls
        per model response, so an id alone names no one tool, and a later call re-sends
        the message under the name it first had."""
        ran: dict[tuple[str, str], list[ToolSpan]] = defaultdict(list)
        for tool in sorted(self.tools, key=lambda t: t.start_ns):
            if tool.call_id:
                ran[(tool.question, tool.call_id)].append(tool)
        named: dict[tuple[str, str], str] = {}  # (question, message digest) -> tool name
        for call in sorted(self.calls, key=lambda c: c.start_ns):
            for message in (m for m in call.messages or () if m.role == "tool"):
                tools = ran.get((call.question, message.tool_call_id))
                if not tools:
                    continue
                key = (call.question, message.digest)
                if key not in named:
                    at = bisect.bisect_right(tools, call.start_ns, key=lambda t: t.start_ns)
                    # none started by the call (clocks apart): the first with the id
                    named[key] = tools[max(at - 1, 0)].name
                message.tool_name = named[key]

    def finish(self, files: list[Path]) -> SpanSet:
        def question_of(trace: str, own: str) -> str:
            return own or self._trace_question.get(trace, trace)

        for call in self.calls:
            call.question = question_of(call.trace_id, call.question)
        for tool in self.tools:
            tool.question = question_of(tool.trace_id, tool.question)
        self._name_tool_messages()
        rules = self.spec.cohorts
        questions: dict[str, QuestionInfo] = {}
        for (trace, own), seen in self._seen.items():
            info = questions.setdefault(
                question_of(trace, own),
                QuestionInfo("", [], seen.start_ns, seen.end_ns, rule=len(rules)),
            )
            info.trace_ids.append(trace)
            info.start_ns, info.end_ns = (
                min(info.start_ns, seen.start_ns),
                max(info.end_ns, seen.end_ns),
            )
            info.held_back |= seen.held_back
            info.rule = min(info.rule, seen.rule)
            for version, (first, last) in seen.prompt_versions.items():
                _widen(info.prompt_versions, version, first, last)
        for info in questions.values():
            info.cohort = rules[info.rule].name if info.rule < len(rules) else UNASSIGNED
            info.trace_ids = sorted(set(info.trace_ids))
        with_calls = {c.question for c in self.calls}
        return SpanSet(
            calls=self.calls,
            tools=[t for t in self.tools if t.question in with_calls],
            questions={q: i for q, i in questions.items() if q in with_calls},
            files=files,
            dropped_questions=len(questions.keys() - with_calls),
        )


def _trace_questions(files: Sequence[Path], key: str) -> dict[str, str]:
    """Trace -> the question its first span carrying `key` names: a first pass over the
    spans that keeps one attribute of each."""
    named: dict[str, str] = {}
    for path in files:
        for span in _file_spans(path):
            if own := str(span.attrs.get(key) or ""):
                named.setdefault(span.trace_id, own)
    return named


def read_spans(
    paths: Sequence[Path],
    spec: CohortFile,
    cited: Mapping[str, Cited],
    *,
    counts: DefinitionCounts | None = None,
    holdback_attribute: str = "",
) -> SpanSet:
    """Every generation and tool span under `paths`, grouped by question. No text outlives
    the span it came in: a .jsonl file is read a line at a time, a .json export a whole
    file at a time."""
    files = _span_files(paths)
    key = spec.question_attribute
    # A tool result is matched against its question's citations as it is read, and an
    # export written in end order brings a trace's children before the root naming it.
    traces = _trace_questions(files, key) if key and cited else {}
    reader = _SpanReader(spec, cited, counts, holdback_attribute, traces)
    for path in files:
        for span in _file_spans(path):
            reader.add(span)
    spans = reader.finish(files)
    if not spans.calls:
        raise SetupError(f"no generation span in {len(files)} files")
    return spans


# --- per-call decomposition ----------------------------------------------------------


class Part(NamedTuple):
    tokens: int
    cost_usd: float | None  # None when the call is unpriced or carried no usage
    label: Label
    by_class: Mapping[str, int] = _NO_CLASSES  # definitions and tool results, by ToolClass


class _Region(NamedTuple):
    component: str
    size: int
    exact: bool
    tool_class: str = ""


def input_shares(call: Call, setting: str) -> tuple[int, int, int, bool]:
    """(uncached, cache read, cache write, whether input_tokens included the cache). The
    conventions count cached tokens in input_tokens, but some exporters report only the
    uncached share: `auto` reads it that way when the cache shares exceed the input."""
    read, write = call.cache_read, call.cache_write
    includes = setting == "true" or (setting == "auto" and read + write <= call.input_tokens)
    uncached = max(0, call.input_tokens - read - write) if includes else call.input_tokens
    return uncached, read, write, includes


def call_tokens(call: Call, setting: str) -> int:
    """The tokens one call used: its whole input, cached shares included, and its output."""
    uncached, read, write, _ = input_shares(call, setting)
    return uncached + read + write + call.output_tokens


def _scale_to(weights: Sequence[int], target: int) -> list[int]:
    """`weights` scaled to sum to `target`: each floored, and the last positive weight
    takes the rounding. All-zero weights stay zero."""
    total = sum(weights)
    if total <= 0:
        return [0] * len(weights)
    sizes = [w * target // total for w in weights]
    last = max(i for i, w in enumerate(weights) if w > 0)
    sizes[last] += target - sum(sizes)
    return sizes


def _regions(
    call: Call, counts: DefinitionCounts, spec: CohortFile
) -> tuple[list[_Region], dict[str, int], set[str]]:
    """The call's prompt regions in prompt order, the definitions' estimates by class,
    and the components whose source attribute the span lacks. A present but empty source
    (an empty definitions array) is an exact 0, never absent."""
    regions: list[_Region] = []
    missing: set[str] = set()
    definitions_by_class: dict[str, int] = {}
    if call.definitions_hash is None:
        missing.add("definitions")
    else:
        for name, est in call.definitions:
            cls = spec.tool_class(name)
            definitions_by_class[cls] = definitions_by_class.get(cls, 0) + est
        exact = counts.exact("definitions", call.definitions_hash, call.model)
        estimate = sum(definitions_by_class.values())
        size = estimate if exact is None else exact
        regions.append(_Region("definitions", size, exact is not None or not estimate))
    if call.system_tokens is None:
        missing.add("system")
    else:
        exact = counts.exact("system", call.system_hash, call.model)
        size = call.system_tokens if exact is None else exact
        regions.append(_Region("system", size, exact is not None or not call.system_tokens))
    if call.messages is None:
        missing.update(("history", "tool_results"))
    for m in call.messages or ():
        if m.role == "tool":
            cls = spec.tool_class(m.tool_name)
            regions.append(_Region("tool_results", m.est_tokens, not m.est_tokens, cls))
        else:
            regions.append(_Region("history", m.est_tokens, not m.est_tokens))
    return regions, definitions_by_class, missing


def _fit(regions: list[_Region], whole: int, complete: bool) -> list[_Region]:
    """The regions sized against the call's input `whole`. Counted regions keep their
    count. With every source present the estimates scale so all regions sum to `whole`;
    with one absent they are never scaled up, only down to fit."""
    estimated = [i for i, r in enumerate(regions) if not r.exact]
    estimate = sum(regions[i].size for i in estimated)
    room = max(0, whole - sum(r.size for r in regions if r.exact))
    if not estimate or (not complete and estimate <= room):
        return regions
    fitted = list(regions)
    for i, size in zip(
        estimated, _scale_to([regions[i].size for i in estimated], room), strict=True
    ):
        fitted[i] = regions[i]._replace(size=size)
    return fitted


def _leftover_at(regions: Sequence[_Region], missing: set[str]) -> int:
    """Where in the prompt the input no region accounts for sits: in the place of the
    first absent region (first of all when the definitions are absent, which a cache
    read usually covers), else at the end."""
    if "definitions" in missing:
        return 0
    if "system" in missing:
        return sum(r.component == "definitions" for r in regions)
    return len(regions)


def decompose_call(call: Call, counts: DefinitionCounts, spec: CohortFile) -> dict[str, Part]:
    """One call's tokens and cost by component. Whatever input the regions leave is
    `unsplit_input`, in the place of the first absent region. Cache reads cover the
    prompt's first tokens, cache writes the next and the rest is fresh, each at its own
    rate; a span without usage gives its regions' estimates and no cost."""
    uncached, read, write, _ = input_shares(call, spec.input_includes_cache)
    whole = uncached + read + write
    regions, definitions_by_class, missing = _regions(call, counts, spec)
    unsplit = 0
    if call.usage_exact:
        regions = _fit(regions, whole, complete=not missing)
        unsplit = max(0, whole - sum(r.size for r in regions))
    rates: TokenRates | None = None
    write_rate = 0.0
    if call.usage_exact and is_priced_for(call.model, embedding=False):
        rates = token_rates_per_1k(call.model, input_tokens=whole)
        write_rate = rates.cache_write_1h if spec.cache_write_ttl == "1h" else rates.cache_write_5m
    tokens = dict.fromkeys(COMPONENTS, 0)
    cost = dict.fromkeys(COMPONENTS, 0.0)
    results_by_class: Counter[str] = Counter()
    read_left, write_left = read, write
    at = _leftover_at(regions, missing)
    for region in [*regions[:at], _Region("unsplit_input", unsplit, True), *regions[at:]]:
        cached = min(region.size, read_left)
        written = min(region.size - cached, write_left)
        read_left, write_left = read_left - cached, write_left - written
        tokens[region.component] += region.size
        if region.tool_class:
            results_by_class[region.tool_class] += region.size
        if rates is not None:
            fresh = region.size - cached - written
            cost[region.component] += (
                cached * rates.cache_read + written * write_rate + fresh * rates.fresh
            ) / 1000.0
    tokens["reasoning"] = min(call.reasoning, call.output_tokens)
    tokens["output"] = call.output_tokens - tokens["reasoning"]
    if rates is not None:
        cost["output"] = tokens["output"] * rates.output / 1000.0
        cost["reasoning"] = tokens["reasoning"] * rates.output / 1000.0

    labels: dict[str, Label] = {
        name: "unavailable"
        if name in missing
        else "exact"
        if all(r.exact for r in regions if r.component == name)
        else "estimated"
        for name in REGIONS
    }
    if call.usage_exact:
        residual_exact = not unsplit or all(r.exact for r in regions)
        labels["unsplit_input"] = "exact" if residual_exact else "estimated"
        labels["output"] = labels["reasoning"] = "exact"
    else:
        labels["unsplit_input"] = labels["output"] = labels["reasoning"] = "unavailable"
    split = _scale_to(list(definitions_by_class.values()), tokens["definitions"])
    by_class = {
        "definitions": dict(zip(definitions_by_class, split, strict=True)),
        "tool_results": dict(results_by_class),
    }
    return {
        name: Part(
            tokens[name],
            None if rates is None else cost[name],
            labels[name],
            by_class.get(name, _NO_CLASSES),
        )
        for name in COMPONENTS
    }


# --- per-question time, turns, batches and evidence ----------------------------------


@dataclass(frozen=True, slots=True)
class TimeSplit:
    wall_ms: int
    model_ms: int
    critical_tool_ms: int
    serial_tool_ms: int
    gap_ms: int
    overlap_ms: int  # tools overlapping generations: wall time came out below model + tool time
    batches: int


def _ms(ns: int) -> int:
    return (ns + 500_000) // 1_000_000


def _union_ns(intervals: Iterable[tuple[int, int]]) -> int:
    total, reach = 0, None
    for start, end in sorted(intervals):
        if reach is None or start > reach:
            total, reach = total + end - start, end
        elif end > reach:
            total, reach = total + end - reach, end
    return total


def assign_batches(calls: Sequence[Call], tools: Sequence[ToolSpan]) -> list[list[ToolSpan]]:
    """The tool batch after each generation: batch i+1 holds the tool spans that started
    at or after generation i started and before generation i+1 did, wherever they end;
    batch 0 holds those that started before any generation. `calls` are in start order."""
    starts = [c.start_ns for c in calls]
    batches: list[list[ToolSpan]] = [[] for _ in range(len(calls) + 1)]
    for tool in tools:
        batches[bisect.bisect_right(starts, tool.start_ns)].append(tool)
    return batches


def time_split(
    calls: Sequence[Call], tools: Sequence[ToolSpan], *, wall: tuple[int, int] | None = None
) -> TimeSplit:
    """Wall time W (`wall`, else the calls' and tools' extent) = model time M (the union of
    generation intervals) + critical-path tool time T (each batch's slowest call) + gap G.
    A negative G reads as overlap, with the gap 0."""
    if wall is None:
        starts = [c.start_ns for c in calls] + [t.start_ns for t in tools]
        ends = [c.end_ns for c in calls] + [t.end_ns for t in tools]
        wall = (min(starts), max(ends))
    batches = [b for b in assign_batches(calls, tools) if b]
    wall_ms = _ms(wall[1] - wall[0])
    model_ms = _ms(_union_ns((c.start_ns, c.end_ns) for c in calls))
    critical_ms = _ms(sum(max(t.end_ns - t.start_ns for t in b) for b in batches))
    gap = wall_ms - model_ms - critical_ms
    return TimeSplit(
        wall_ms=wall_ms,
        model_ms=model_ms,
        critical_tool_ms=critical_ms,
        serial_tool_ms=_ms(sum(t.end_ns - t.start_ns for t in tools)),
        gap_ms=max(gap, 0),
        overlap_ms=max(-gap, 0),
        batches=len(batches),
    )


def count_turns(calls: Sequence[Call], gap_ns: int) -> int:
    """A call opens a turn when its input holds more user messages than the previous
    call's; without messages on both, when it starts over `gap_ns` after the previous
    call ended. `calls` are in start order."""
    turns, previous = 0, None
    for call in calls:
        if previous is None:
            turns = 1
        elif call.messages is not None and previous.messages is not None:
            turns += _users(call) > _users(previous)
        else:
            turns += call.start_ns - previous.end_ns > gap_ns
        previous = call
    return turns


def _users(call: Call) -> int:
    return sum(m.role == "user" for m in call.messages or ())


def first_evidence(
    calls: Sequence[Call],
    tools: Sequence[ToolSpan],
    has_map: bool,
    *,
    wall_start: int,
    input_includes_cache: str = "auto",
) -> tuple[Literal["found", "not_found", "unavailable"], int | None, int | None]:
    """(state, ms from the question's start, tokens of the calls that ended by then) of
    the first tool result, in end order, that holds an id or link the answer cites. The
    tokens are None when any of those calls carried no usage: never an undercount."""
    if not has_map:
        return "unavailable", None, None
    hit = min((t for t in tools if t.cites), key=lambda t: t.end_ns, default=None)
    if hit is None:
        return "not_found", None, None
    spent = [c for c in calls if c.end_ns <= hit.end_ns]
    tokens = None
    if all(c.usage_exact for c in spent):
        tokens = sum(call_tokens(c, input_includes_cache) for c in spent)
    return "found", _ms(hit.end_ns - wall_start), tokens


def live_query_steps(
    calls: Sequence[Call], batches: Sequence[Sequence[ToolSpan]], patterns: Sequence[str]
) -> tuple[int, int]:
    """(steps, a generation and its tool batch, whose batch holds a live-query call; those
    of them whose generation started after an earlier live-query result returned: a
    dependent chain rather than a parallel batch). `batches` come from assign_batches."""
    live = dependent = 0
    returned = min((t.end_ns for t in batches[0] if _matches(t.name, patterns)), default=None)
    for call, batch in zip(calls, batches[1:], strict=True):
        ends = [t.end_ns for t in batch if _matches(t.name, patterns)]
        if not ends:
            continue
        live += 1
        dependent += returned is not None and call.start_ns >= returned
        returned = min(ends) if returned is None else min(returned, *ends)
    return live, dependent


# --- statements ----------------------------------------------------------------------


@dataclass(slots=True)
class StatementTally:
    statements: int = 0
    failed: int = 0
    by_class: Counter[str] = field(default_factory=Counter)
    reissued_changed_shape: int = 0
    reissued_same_shape: int = 0
    unmatched_rows: int = 0  # a cohort's: query-log rows that name no question of it

    def add(self, other: StatementTally) -> None:
        self.statements += other.statements
        self.failed += other.failed
        self.by_class.update(other.by_class)
        self.reissued_changed_shape += other.reissued_changed_shape
        self.reissued_same_shape += other.reissued_same_shape
        self.unmatched_rows += other.unmatched_rows


_LITERAL_STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'")
_LITERAL_NUMBER = re.compile(r"\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")


def statement_shape(statement: str) -> str:
    """The statement with quoted strings as ?, numbers as 0, whitespace collapsed and
    lower-cased: two statements of one shape differ only in their literals."""
    shape = _LITERAL_NUMBER.sub("0", _LITERAL_STRING.sub("?", statement))
    return _WHITESPACE.sub(" ", shape).strip().lower()


def _seconds(value: Any) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    when = datetime.fromisoformat(str(value))
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


def statement_failures(
    rows: Iterable[Mapping[str, Any]], spec: QueryLogSpec, retry_window_s: float
) -> dict[str, StatementTally]:
    """Per question: statements, failures by error class, and re-issues. The statement
    that follows a failure in the same question within `retry_window_s` is its re-issue,
    with a changed shape or the same shape."""
    columns = spec.columns
    classes = [(name, re.compile(pattern)) for name, pattern in spec.error_classes.items()]
    by_question: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
    for n, row in enumerate(rows, 1):
        try:
            when = _seconds(row[columns["ts"]])
        except (KeyError, TypeError, ValueError) as e:
            raise SetupError(f"query log: row {n} {columns['ts']} is not a time ({e})") from e
        statement, error = row.get(columns["statement"]), row.get(columns["error"])
        by_question[str(row.get(columns["question"]) or "")].append(
            (when, str(statement or ""), str(error or ""))
        )
    tallies: dict[str, StatementTally] = {}
    for question, items in by_question.items():
        tally = tallies[question] = StatementTally()
        failure: tuple[float, str] | None = None
        for when, statement, error in sorted(items, key=lambda item: item[0]):
            tally.statements += 1
            shape = statement_shape(statement)
            if failure is not None and when - failure[0] <= retry_window_s:
                if shape == failure[1]:
                    tally.reissued_same_shape += 1
                else:
                    tally.reissued_changed_shape += 1
            failure = None
            if error:
                tally.failed += 1
                tally.by_class[next((c for c, rx in classes if rx.search(error)), "other")] += 1
                failure = (when, shape)
    return tallies


# --- integrations --------------------------------------------------------------------


def _week(when: datetime) -> date:
    day = when.astimezone(UTC).date()
    return day - timedelta(days=day.weekday())


def integration_counts(
    tools: Sequence[ToolSpan],
    question_cohort: Mapping[str, str],
    question_start: Mapping[str, datetime],
    held_back: frozenset[str],
    imap: IntegrationMap,
) -> dict[str, dict[str, dict[date, tuple[int, int, int]]]]:
    """cohort -> integration -> week (its Monday, UTC) -> (fallback questions, questions in
    scope, lookup calls). A question is in scope when its cohort is the integration's, it
    started at or after the cutover and it is not held back; it falls back when it called
    a read tool. A lookup-tool call counts apart, never as a fallback."""
    called: dict[str, list[str]] = defaultdict(list)
    for tool in tools:
        called[tool.question].append(tool.name)
    cells: dict[str, dict[str, dict[date, list[int]]]] = defaultdict(dict)
    for integration in imap.integrations:
        for cohort in integration.cohorts:
            cells[cohort][integration.name] = {}
        for question, cohort in question_cohort.items():
            start = question_start[question]
            if (
                cohort not in integration.cohorts
                or question in held_back
                or (integration.cutover is not None and start < integration.cutover)
            ):
                continue
            names = called.get(question, [])
            lookups = [_matches(n, integration.lookup_tools) for n in names]
            fallback = any(
                _matches(n, integration.read_tools) and not lookup
                for n, lookup in zip(names, lookups, strict=True)
            )
            cell = cells[cohort][integration.name].setdefault(_week(start), [0, 0, 0])
            cell[0] += fallback
            cell[1] += 1
            cell[2] += sum(lookups)
    return {
        cohort: {
            name: {week: (c[0], c[1], c[2]) for week, c in sorted(weeks.items())}
            for name, weeks in by_name.items()
        }
        for cohort, by_name in cells.items()
    }


# --- records and aggregation ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Component:
    tokens: int
    cost_usd: float | None  # None when any call in it is unpriced, or none carried usage
    label: Label
    missing_share: float = 0.0  # calls lacking the source attribute / calls
    by_class: Mapping[str, int] = field(default_factory=dict)  # definitions and tool_results
    mean: float = 0.0  # tokens per question
    median: float = 0.0


@dataclass(frozen=True, slots=True)
class QuestionRecord:  # one line of questions.jsonl
    question: str
    cohort: str
    trace_ids: tuple[str, ...]
    calls: int
    turns: int
    batches: int
    tool_calls: int
    tokens: Mapping[str, int]
    labels: Mapping[str, Label]
    cost_usd: Mapping[str, float | None]
    wall_ms: int
    model_ms: int
    critical_tool_ms: int
    serial_tool_ms: int
    gap_ms: int
    overlap_ms: int
    index_tool_ms: int  # critical-path time of the Loom and consumer read tools alone
    first_evidence: Literal["found", "not_found", "unavailable"]
    first_evidence_ms: int | None
    tokens_to_first_evidence: int | None
    failed_statements: int
    failed_by_class: Mapping[str, int]
    reissued_changed_shape: int
    reissued_same_shape: int
    # Live-query steps (a generation and its tool batch), not user turns: the names are
    # the report's. None without live_query_tools.
    live_query_turns: int | None
    dependent_chain_turns: int | None
    tools: Mapping[str, Mapping[str, int]]  # name -> calls, errors, result_tokens, ms

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _fold_label(labels: Iterable[Label]) -> Label:
    seen = set(labels)
    if "unavailable" in seen:
        return "unavailable"
    return "estimated" if "estimated" in seen else "exact"


def _cost(calls: Sequence[Call], costs: Iterable[float | None]) -> float | None:
    """The sum over the calls with usage; None when any of them is unpriced or none
    carried usage, never a 0 that no call measured."""
    total, measured = 0.0, False
    for call, cost in zip(calls, costs, strict=True):
        if not call.usage_exact:
            continue
        if cost is None:
            return None
        total, measured = total + cost, True
    return total if measured else None


def question_record(
    question: str,
    info: QuestionInfo,
    calls: Sequence[Call],
    parts: Sequence[Mapping[str, Part]],
    tools: Sequence[ToolSpan],
    spec: CohortFile,
    *,
    has_map: bool,
    tally: StatementTally | None,
    turn_gap_ns: int,
) -> QuestionRecord:
    """One question's figures. `calls` and `tools` are its own, in start order."""
    batches = assign_batches(calls, tools)
    split = time_split(calls, tools, wall=(info.start_ns, info.end_ns))
    state, evidence_ms, evidence_tokens = first_evidence(
        calls,
        tools,
        has_map,
        wall_start=info.start_ns,
        input_includes_cache=spec.input_includes_cache,
    )
    live = dependent = None
    if spec.live_query_tools:
        live, dependent = live_query_steps(calls, batches, spec.live_query_tools)
    index_ns = sum(
        max(
            (t.end_ns - t.start_ns for t in b if spec.tool_class(t.name) in INDEX_CLASSES),
            default=0,
        )
        for b in batches
    )
    per_tool: dict[str, dict[str, int]] = {}
    for tool in tools:
        figures = per_tool.setdefault(
            tool.name, dict.fromkeys(("calls", "errors", "result_tokens", "ms"), 0)
        )
        figures["calls"] += 1
        figures["errors"] += tool.error
        figures["result_tokens"] += tool.result_tokens
        figures["ms"] += _ms(tool.end_ns - tool.start_ns)
    tally = tally or StatementTally()
    return QuestionRecord(
        question=question,
        cohort=info.cohort,
        trace_ids=tuple(info.trace_ids),
        calls=len(calls),
        turns=count_turns(calls, turn_gap_ns),
        batches=split.batches,
        tool_calls=len(tools),
        tokens={c: sum(p[c].tokens for p in parts) for c in COMPONENTS},
        labels={c: _fold_label(p[c].label for p in parts) for c in COMPONENTS},
        cost_usd={c: _cost(calls, (p[c].cost_usd for p in parts)) for c in COMPONENTS},
        wall_ms=split.wall_ms,
        model_ms=split.model_ms,
        critical_tool_ms=split.critical_tool_ms,
        serial_tool_ms=split.serial_tool_ms,
        gap_ms=split.gap_ms,
        overlap_ms=split.overlap_ms,
        index_tool_ms=_ms(index_ns),
        first_evidence=state,
        first_evidence_ms=evidence_ms,
        tokens_to_first_evidence=evidence_tokens,
        failed_statements=tally.failed,
        failed_by_class=dict(tally.by_class),
        reissued_changed_shape=tally.reissued_changed_shape,
        reissued_same_shape=tally.reissued_same_shape,
        live_query_turns=live,
        dependent_chain_turns=dependent,
        tools=per_tool,
    )


def _iso(ns: int) -> str:
    when = datetime.fromtimestamp(ns // 1_000_000_000, tz=UTC)
    when = when.replace(microsecond=ns // 1000 % 1_000_000)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _spread(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "total": sum(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
    }


def _first_last(spans: Mapping[str, Sequence[int]]) -> list[list[str]]:
    by_first = sorted(spans.items(), key=lambda kv: kv[1][0])
    return [[name, _iso(first), _iso(last)] for name, (first, last) in by_first]


def _components(
    records: Sequence[QuestionRecord], calls: Sequence[Call], parts: Sequence[Mapping[str, Part]]
) -> dict[str, dict[str, Any]]:
    components = {}
    for name in COMPONENTS:
        labels = [p[name].label for p in parts]
        by_class: Counter[str] = Counter()
        for p in parts:
            by_class.update(p[name].by_class)
        per_question = [r.tokens[name] for r in records]
        components[name] = asdict(
            Component(
                tokens=sum(per_question),
                cost_usd=_cost(calls, (p[name].cost_usd for p in parts)),
                label=_fold_label(labels),
                missing_share=labels.count("unavailable") / len(calls),
                by_class={c: by_class[c] for c in TOOL_CLASSES}
                if name in ("definitions", "tool_results")
                else {},
                mean=statistics.fmean(per_question),
                median=statistics.median(per_question),
            )
        )
    return components


def _sum_check(
    calls: Sequence[Call], parts: Sequence[Mapping[str, Part]], setting: str
) -> dict[str, Any]:
    """The components of the calls with usage against that usage; a call whose regions
    overflow its input (an exact count above it) is named."""
    measured = [(c, p) for c, p in zip(calls, parts, strict=True) if c.usage_exact]
    usage = sum(call_tokens(c, setting) for c, _ in measured)
    found = sum(p[n].tokens for _, p in measured for n in COMPONENTS)
    rel = abs(found - usage) / usage if usage else 0.0
    overflow = [
        c.span_id or f"{c.trace_id}@{c.start_ns}"
        for c, p in measured
        if sum(p[n].tokens for n in INPUT_COMPONENTS) != call_tokens(c, setting) - c.output_tokens
    ]
    return {
        "rel": rel,
        "ok": rel <= SUM_TOLERANCE,
        "calls": len(measured),
        "overflow_calls": overflow,
    }


def _statements(tally: StatementTally, turns: int) -> dict[str, Any]:
    by_class = dict(sorted(tally.by_class.items()))

    def per_turn(value: int) -> float | None:
        return value / turns if turns else None

    return {
        "statements": tally.statements,
        "unmatched_rows": tally.unmatched_rows,
        "failed": tally.failed,
        "failed_by_class": by_class,
        "reissued_changed_shape": tally.reissued_changed_shape,
        "reissued_same_shape": tally.reissued_same_shape,
        "per_turn": {
            "failed": per_turn(tally.failed),
            "failed_by_class": {k: per_turn(v) for k, v in by_class.items()},
            "reissued_changed_shape": per_turn(tally.reissued_changed_shape),
            "reissued_same_shape": per_turn(tally.reissued_same_shape),
        },
    }


def cohort_section(
    records: Sequence[QuestionRecord],
    calls: Sequence[Call],
    parts: Sequence[Mapping[str, Part]],
    tools: Sequence[ToolSpan],
    infos: Sequence[QuestionInfo],
    spec: CohortFile,
    *,
    statements: StatementTally | None,
    integrations: Mapping[str, Mapping[date, tuple[int, int, int]]] | None,
) -> dict[str, Any]:
    """One cohort's section of components.json, its per-question means and medians beside
    the totals. `spend_share` and `traffic_share` are left to the caller, which sees every
    cohort."""
    components = _components(records, calls, parts)
    measured = [(c, p) for c, p in zip(calls, parts, strict=True) if c.usage_exact]
    unpriced = sum(not is_priced_for(c.model, embedding=False) for c, _ in measured)
    priced_cost = None
    if measured:
        priced_cost = sum(p[n].cost_usd or 0.0 for _, p in measured for n in COMPONENTS)
    turns, batches = sum(r.turns for r in records), sum(r.batches for r in records)
    tool_calls, wall = sum(r.tool_calls for r in records), sum(r.wall_ms for r in records)
    total_tokens = sum(c["tokens"] for c in components.values())
    shares = {n: c["tokens"] / total_tokens if total_tokens else 0.0 for n, c in components.items()}
    shares["tool_time"] = sum(r.critical_tool_ms for r in records) / wall if wall else 0.0
    shares["index_tool_time"] = sum(r.index_tool_ms for r in records) / wall if wall else 0.0
    models: dict[str, list[int]] = {}
    for call in calls:
        _widen(models, call.model, call.start_ns, call.end_ns)
    versions: dict[str, list[int]] = {}
    for info in infos:
        for version, (first, last) in info.prompt_versions.items():
            _widen(versions, version, first, last)
    found = [r for r in records if r.first_evidence == "found"]
    evidence_tokens = [
        r.tokens_to_first_evidence for r in found if r.tokens_to_first_evidence is not None
    ]
    tool_classes = Counter(spec.tool_class(t.name) for t in tools)
    live = spec.live_query_tools
    return {
        "questions": len(records),
        "calls": len(calls),
        "turns": turns,
        "batches": batches,
        "tool_calls": tool_calls,
        "per_question": {
            key: _spread([getattr(r, key) for r in records])
            for key in ("calls", "turns", "batches", "tool_calls")
        },
        "components": components,
        "cost_usd": None if unpriced else priced_cost,
        "cost_usd_priced": priced_cost,
        "unpriced_share": unpriced / len(measured) if measured else 0.0,
        # the cost covers the calls with usage alone: this share of calls is not in it
        "no_usage_share": 1 - len(measured) / len(calls),
        "time": {
            **{key: _spread([getattr(r, key) for r in records]) for key in TIME_KEYS},
            "parallelism": tool_calls / batches if batches else None,
        },
        "first_evidence": {
            **{s: sum(r.first_evidence == s for r in records) for s in EVIDENCE_STATES},
            "ms": _spread([r.first_evidence_ms or 0 for r in found]),
            "tokens": _spread(evidence_tokens),
            # found questions with a call without usage by then: not in `tokens`
            "tokens_left_out": len(found) - len(evidence_tokens),
        },
        "statements": None if statements is None else _statements(statements, turns),
        "sum_check": _sum_check(calls, parts, spec.input_includes_cache),
        "window_start": _iso(min(i.start_ns for i in infos)),
        "window_end": _iso(max(i.end_ns for i in infos)),
        "spend_share": None,
        "traffic_share": None,
        "shares": shares,
        "models": _first_last(models),
        "prompt_versions": _first_last(versions),
        # live-query steps (a generation and its tool batch), not user turns
        "live_query_turns": sum(r.live_query_turns or 0 for r in records) if live else None,
        "dependent_chain_turns": sum(r.dependent_chain_turns or 0 for r in records)
        if live
        else None,
        "integrations": None
        if integrations is None
        else {
            name: {week.isoformat(): list(cell) for week, cell in weeks.items()}
            for name, weeks in integrations.items()
        },
        "tool_calls_by_class": {c: tool_classes[c] for c in TOOL_CLASSES},
        "tokens_basis": "measured" if all(c.usage_exact for c in calls) else "estimated",
    }


TIME_KEYS: Final = (
    "wall_ms",
    "model_ms",
    "critical_tool_ms",
    "serial_tool_ms",
    "gap_ms",
    "overlap_ms",
    "index_tool_ms",
)
EVIDENCE_STATES: Final = ("found", "not_found", "unavailable")


def _files_sha256(files: Sequence[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        with path.open("rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
    return digest.hexdigest()


def decompose(
    args: argparse.Namespace, counts: DefinitionCounts
) -> tuple[dict[str, Any], list[QuestionRecord]]:
    """components.json and the question records of one run's inputs."""
    spec = load_cohorts(args.cohorts)
    cited = load_citation_map(args.citation_map) if args.citation_map else {}
    imap = load_integration_map(args.integration_map, spec) if args.integration_map else None
    query_log = None  # the cohort file's query_log section, when a query log is given
    rows: list[dict[str, Any]] = []
    if args.query_log:
        query_log = spec.query_log
        if query_log is None:
            raise SetupError("query log given but the cohort file has no query_log section")
        rows = load_query_log(args.query_log)
    holdback = imap.holdback_attribute if imap else ""
    spans = read_spans(args.spans, spec, cited, counts=counts, holdback_attribute=holdback)
    infos = spans.questions
    # The query log's statements count toward the questions of the cohort it names alone;
    # a row of another question, or of one the spans lack, is counted as unmatched.
    tallies: dict[str, StatementTally] = {}
    logged = StatementTally()
    if query_log is not None:
        for question, tally in statement_failures(rows, query_log, args.retry_window_s).items():
            info = infos.get(question)
            if info is not None and info.cohort == query_log.cohort:
                tallies[question] = tally
                logged.add(tally)
            else:
                logged.unmatched_rows += tally.statements

    calls_of: dict[str, list[Call]] = defaultdict(list)
    for call in sorted(spans.calls, key=lambda c: c.start_ns):
        calls_of[call.question].append(call)
    tools_of: dict[str, list[ToolSpan]] = defaultdict(list)
    for tool in sorted(spans.tools, key=lambda t: t.start_ns):
        tools_of[tool.question].append(tool)
    parts_of = {q: [decompose_call(c, counts, spec) for c in cs] for q, cs in calls_of.items()}
    order = {r.name: i for i, r in enumerate(spec.cohorts)}
    questions = sorted(infos, key=lambda q: (order.get(infos[q].cohort, len(order)), q))
    records = [
        question_record(
            q,
            infos[q],
            calls_of[q],
            parts_of[q],
            tools_of[q],
            spec,
            has_map=q in cited,
            tally=tallies.get(q),
            turn_gap_ns=int(args.turn_gap_s * 1e9),
        )
        for q in questions
    ]
    counted = None
    if imap is not None:
        counted = integration_counts(
            spans.tools,
            {q: i.cohort for q, i in infos.items()},
            {q: datetime.fromtimestamp(i.start_ns / 1e9, tz=UTC) for q, i in infos.items()},
            frozenset(q for q, i in infos.items() if i.held_back),
            imap,
        )
    sections: dict[str, dict[str, Any]] = {}
    for cohort in dict.fromkeys(infos[q].cohort for q in questions):
        mine = [q for q in questions if infos[q].cohort == cohort]
        sections[cohort] = cohort_section(
            [r for r in records if r.cohort == cohort],
            [c for q in mine for c in calls_of[q]],
            [p for q in mine for p in parts_of[q]],
            [t for q in mine for t in tools_of[q]],
            [infos[q] for q in mine],
            spec,
            statements=logged if query_log is not None and cohort == query_log.cohort else None,
            integrations=None if counted is None else counted.get(cohort, {}),
        )
    costs = [s["cost_usd"] for s in sections.values()]
    total_cost = None if None in costs else sum(costs)
    for section in sections.values():
        section["spend_share"] = section["cost_usd"] / total_cost if total_cost else None
        section["traffic_share"] = section["questions"] / len(records)
    read_as = Counter(
        input_shares(c, spec.input_includes_cache)[3] for c in spans.calls if c.usage_exact
    )
    report = {
        "version": 1,
        "inputs": {"files": [str(p) for p in spans.files], "sha256": _files_sha256(spans.files)},
        "counting": "exact" if counts.asks else "estimated",
        "input_includes_cache": spec.input_includes_cache,
        "input_read_as": {"including_cache": read_as[True], "uncached_only": read_as[False]},
        "cache_write_ttl": spec.cache_write_ttl,
        "count_failures": counts.failures,
        "questions_without_generation": spans.dropped_questions,
        # the query log's counts, also when the spans hold no question of its cohort
        "query_log": None
        if query_log is None
        else {
            "cohort": query_log.cohort,
            "cohort_in_spans": query_log.cohort in sections,
            "statements": logged.statements,
            "unmatched_rows": logged.unmatched_rows,
        },
        "cohorts": sections,
    }
    return report, records


# --- components.md -------------------------------------------------------------------

PRINTED: Final[Mapping[str, str]] = {
    "definitions": "tool definitions",
    "system": "system",
    "history": "history",
    "tool_results": "tool results",
    "unsplit_input": "unsplit input",
    "output": "output",
    "reasoning": "reasoning",
}
Cohort = Mapping[str, Any]
Cell = Callable[[Cohort], str]


def _num(value: float | None, digits: int = 0) -> str:
    return "-" if value is None else f"{value:,.{digits}f}"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def _two(value: float | None) -> str:
    return _num(value, 2)


def _at(*path: str, show: Callable[[Any], str] = str) -> Cell:
    """A cell showing the value at `path` in a cohort section; a missing step shows -."""

    def cell(section: Cohort) -> str:
        value: Any = section
        for key in path:
            if not isinstance(value, Mapping) or value.get(key) is None:
                return "-"
            value = value[key]
        return show(value)

    return cell


def _token_cell(name: str) -> Cell:
    def cell(section: Cohort) -> str:
        component = section["components"][name]
        text = f"{_num(component['mean'])} ({component['label']}"
        if component["label"] == "unavailable":
            text += f", missing in {_pct(component['missing_share'])} of calls"
        return text + ")"

    return cell


def _per_question_cell(name: str, cls: str) -> Cell:
    return lambda s: _num(s["components"][name]["by_class"][cls] / s["questions"])


def _cost_cell(component: str | None) -> Cell:
    """A component's cost per question, or the cohort's with `component` None, and the
    shares of calls it leaves out: those whose spans lack the region's source, whose
    input then sits in the unsplit input, and those that carried no usage."""

    def cell(section: Cohort) -> str:
        cost = section["components"][component]["cost_usd"] if component else section["cost_usd"]
        no_usage = section["no_usage_share"]
        if no_usage == 1:
            return "unavailable (no call carried usage)"
        missing = section["components"][component]["missing_share"] if component in REGIONS else 0
        if missing == 1:
            return f"unavailable (missing in {_pct(missing)} of calls)"
        if cost is None:
            return f"unpriced ({_pct(section['unpriced_share'])} of calls)"
        notes = [
            f"{note} {_pct(share)} of calls"
            for note, share in (("missing in", missing), ("no usage on", no_usage))
            if share
        ]
        text = f"{cost / section['questions']:.6f}"
        return f"{text} ({'; '.join(notes)})" if notes else text

    return cell


def _evidence_tokens(section: Cohort) -> str:
    """The median tokens until the first evidence, and how many found questions it leaves
    out for a call without usage by then."""
    evidence = section["first_evidence"]
    text = _at("tokens", "median", show=_num)(evidence)
    left_out = evidence["tokens_left_out"]
    if not left_out:
        return text
    return f"{text} ({left_out} of {evidence['found']} left out for a call without usage)"


def _chain_share(section: Cohort) -> str:
    """Live-query steps that waited on an earlier live-query result, of all of them."""
    live, chained = section["live_query_turns"], section["dependent_chain_turns"]
    return _pct(chained / live) if live else "-"


def _time_cell(key: str) -> Cell:
    def cell(section: Cohort) -> str:
        spread = section["time"][key]
        return f"{_num(spread['mean'])} / {_num(spread['median'])}"

    return cell


def _table(
    title: str, header: str, sections: Mapping[str, Cohort], rows: Iterable[tuple[str, Cell]]
) -> list[str]:
    names = list(sections)
    lines = [
        f"## {title}",
        "",
        f"| {header} | {' | '.join(names)} |",
        "|" + " --- |" * (len(names) + 1),
    ]
    lines += [
        f"| {label} | {' | '.join(cell(sections[n]) for n in names)} |" for label, cell in rows
    ]
    return [*lines, ""]


def render_markdown(report: Mapping[str, Any]) -> str:
    """components.json as one table per section, with cohorts as columns."""
    sections: Mapping[str, Cohort] = report["cohorts"]
    inputs, read_as = report["inputs"], report["input_read_as"]
    counting = "estimated (UTF-8 bytes / 4)"
    if report["counting"] == "exact":
        failed = report["count_failures"]
        counting = f"exact, from the count endpoint ({failed} failed counts stayed estimated)"
    lines = [
        "# Trace decomposition",
        "",
        f"- Inputs: {len(inputs['files'])} files, sha256 `{inputs['sha256'][:16]}`",
        f"- Definitions and system counted: {counting}",
        f"- Input tokens include the cache: {report['input_includes_cache']} (read as including"
        f" it for {read_as['including_cache']} calls, as the uncached share for"
        f" {read_as['uncached_only']})",
        f"- Cache writes priced at the {report['cache_write_ttl']} rate",
        "- Questions without a generation span, not counted:"
        f" {report['questions_without_generation']}",
    ]
    if logged := report["query_log"]:
        lines.append(
            f"- Query log of {logged['cohort']}: {logged['statements']} statements of its"
            f" questions, {logged['unmatched_rows']} rows matching none"
            + ("" if logged["cohort_in_spans"] else " (the spans hold no question of it)")
        )
    lines.append("")
    lines += _table(
        "Tokens per question",
        "component",
        sections,
        [(PRINTED[c], _token_cell(c)) for c in COMPONENTS],
    )
    for name in ("definitions", "tool_results"):
        title = f"{PRINTED[name].capitalize()} by class (tokens per question)"
        lines += _table(
            title, "class", sections, [(c, _per_question_cell(name, c)) for c in TOOL_CLASSES]
        )
    lines += _table(
        "Cost per question (USD)",
        "component",
        sections,
        [
            *((PRINTED[c], _cost_cell(c)) for c in COMPONENTS),
            ("total", _cost_cell(None)),
            ("spend share", _at("spend_share", show=_pct)),
        ],
    )
    lines += _table(
        "Calls and turns",
        "measure",
        sections,
        [
            ("questions", _at("questions")),
            ("traffic share", _at("traffic_share", show=_pct)),
            ("calls per question", _at("per_question", "calls", "mean", show=_two)),
            ("turns per question", _at("per_question", "turns", "mean", show=_two)),
            ("tool batches per question", _at("per_question", "batches", "mean", show=_two)),
            ("tool calls per question", _at("per_question", "tool_calls", "mean", show=_two)),
            ("tool calls per batch", _at("time", "parallelism", show=_two)),
            ("live-query steps", _at("live_query_turns")),
            ("dependent-chain share", _chain_share),
        ],
    )
    lines += _table(
        "Time to answer (ms per question, mean / median)",
        "part",
        sections,
        [
            ("wall", _time_cell("wall_ms")),
            ("model", _time_cell("model_ms")),
            ("tools on the critical path", _time_cell("critical_tool_ms")),
            ("tools, serial sum", _time_cell("serial_tool_ms")),
            ("gap", _time_cell("gap_ms")),
            ("overlap", _time_cell("overlap_ms")),
            ("tool time share", _at("shares", "tool_time", show=_pct)),
            ("read-tool time share", _at("shares", "index_tool_time", show=_pct)),
        ],
    )
    lines += _table(
        "Time to first evidence",
        "measure",
        sections,
        [
            *((state.replace("_", " "), _at("first_evidence", state)) for state in EVIDENCE_STATES),
            ("ms, median", _at("first_evidence", "ms", "median", show=_num)),
            ("tokens until then, median", _evidence_tokens),
        ],
    )
    tallies = [s["statements"] for s in sections.values() if s["statements"]]
    if tallies:
        show = functools.partial(_num, digits=3)
        classes = sorted({c for t in tallies for c in t["failed_by_class"]})
        lines += _table(
            "Failed or retried reads (per turn)",
            "measure",
            sections,
            [
                ("failed statements", _at("statements", "per_turn", "failed", show=show)),
                *(
                    (f"failed: {c}", _at("statements", "per_turn", "failed_by_class", c, show=show))
                    for c in classes
                ),
                (
                    "re-issued, changed shape",
                    _at("statements", "per_turn", "reissued_changed_shape", show=show),
                ),
                (
                    "re-issued, same shape",
                    _at("statements", "per_turn", "reissued_same_shape", show=show),
                ),
                (
                    "query-log rows matching no question (count)",
                    _at("statements", "unmatched_rows"),
                ),
            ],
        )
    lines += _table(
        "Upstream calls",
        "tool class",
        sections,
        [(c, _at("tool_calls_by_class", c)) for c in TOOL_CLASSES],
    )
    weeks = sorted(
        {
            (i, w)
            for s in sections.values()
            for i, by in (s["integrations"] or {}).items()
            for w in by
        }
    )
    if weeks:

        def fallback(figures: Sequence[int]) -> str:
            return f"{figures[0]} of {figures[1]} (lookups {figures[2]})"

        lines += _table(
            "Fallback rate (questions that called a per-system read tool)",
            "integration, week of",
            sections,
            [(f"{i}, {w}", _at("integrations", i, w, show=fallback)) for i, w in weeks],
        )

    def checked(check: Mapping[str, Any]) -> str:
        return f"{_pct(check['rel'])} {'ok' if check['ok'] else 'FAILED'}"

    lines += _table(
        "Sum check",
        "measure",
        sections,
        [("components against usage", _at("sum_check", show=checked))],
    )
    return "\n".join(lines)


# --- command line --------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trace_decompose.py",
        description="Split exported agent spans into per-cohort token, time and cost components.",
    )
    parser.add_argument(
        "spans", nargs="*", type=Path, metavar="SPANS", help="span files or directories"
    )
    parser.add_argument("--cohorts", type=Path, help="the cohort file (required)")
    parser.add_argument("--citation-map", type=Path, help="JSONL of {question, cited, links}")
    parser.add_argument(
        "--query-log", type=Path, help="JSONL of statements, read through query_log"
    )
    parser.add_argument("--integration-map", type=Path, help="integrations and their cutovers")
    parser.add_argument(
        "--count-endpoint",
        metavar="URL",
        help="POST {model, kind, content}, answered {tokens}; sent no auth header",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--turn-gap-s",
        type=float,
        default=300.0,
        help="without messages, a longer gap opens a turn",
    )
    parser.add_argument(
        "--retry-window-s",
        type=float,
        default=120.0,
        help="a statement this soon after a failure is its re-issue",
    )
    parser.add_argument("--selftest", action="store_true", help="run the fixtures; no network")
    return parser


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cohorts is None:
        parser.error("the following arguments are required: --cohorts")
    if not args.spans:
        parser.error("the following arguments are required: SPANS")
    try:
        with contextlib.ExitStack() as stack:
            client = None
            if args.count_endpoint:
                client = httpx.Client(transport=transport, timeout=COUNT_TIMEOUT_S)
                stack.enter_context(client)
            report, records = decompose(args, DefinitionCounts(args.count_endpoint, client))
    except SetupError as e:
        print(e, file=sys.stderr)
        return EXIT_SETUP
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "components.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    markdown = render_markdown(report)
    (args.out / "components.md").write_text(markdown, encoding="utf-8")
    with (args.out / "questions.jsonl").open("w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r.to_json()) + "\n" for r in records)
    print(markdown, end="")
    failing = {n: s["sum_check"] for n, s in report["cohorts"].items() if not s["sum_check"]["ok"]}
    for name, check in failing.items():
        calls = ", ".join(check["overflow_calls"][:10]) or "none overflows alone"
        print(
            f"sum check failed: cohort {name}: components differ from usage by"
            f" {check['rel']:.2%} (calls: {calls})",
            file=sys.stderr,
        )
    return EXIT_SUM if failing else EXIT_OK


# --- selftest ------------------------------------------------------------------------

SELFTEST_SPANS: Final = (
    "cached_prefix.otlp.json",
    "parallel_batch.otlp.json",
    "missing_definitions.jsonl",
    "mixed_conventions.jsonl",
    "first_evidence.otlp.json",
    "after_cutover.jsonl",
    "non_generation_usage.jsonl",
)
FIXTURE_MODEL: Final = "claude-sonnet-5-5"  # the fixtures' model, priced through the table


def selftest() -> int:
    """Runs every fixture end to end, offline, and checks the figures they pin."""
    with tempfile.TemporaryDirectory() as tmp:
        argv = [
            *(str(FIXTURES / name) for name in SELFTEST_SPANS),
            *("--cohorts", str(FIXTURES / "cohorts.json")),
            *("--citation-map", str(FIXTURES / "citation_map.jsonl")),
            *("--query-log", str(FIXTURES / "query_log.jsonl")),
            *("--integration-map", str(FIXTURES / "integration_map.json")),
            *("--out", tmp),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(argv)
        if code != EXIT_OK:
            print(f"selftest failed: the fixture run exited {code}", file=sys.stderr)
            return 1
        lines = (Path(tmp) / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    records = {r["question"]: r for r in map(json.loads, lines)}
    failed = [what for ok, what in _selftest_checks(records) if not ok]
    for what in failed:
        print(f"selftest failed: {what}", file=sys.stderr)
    if not failed:
        print("selftest ok")
    return 1 if failed else EXIT_OK


def _selftest_checks(records: Mapping[str, Mapping[str, Any]]) -> Iterator[tuple[bool, str]]:
    cached = records["q-cached-prefix"]
    split = [cached["tokens"][c] for c in ("definitions", "system", "history")]
    yield split == [3000, 1000, 6000], "the cached prefix splits 3000 / 1000 / 6000"
    whole = turn_cost_usd(
        FIXTURE_MODEL,
        input_tokens=2000,
        output_tokens=500,
        cache_read_tokens=6000,
        cache_creation_5m_tokens=2000,
    )
    yield abs(sum(cached["cost_usd"].values()) - whole) < 1e-9, "component costs sum to the call's"
    batch = records["q-parallel"]
    timing = (batch["critical_tool_ms"], batch["serial_tool_ms"], batch["batches"])
    yield timing == (900, 1500, 1), "a parallel batch adds only its slowest call"
    parts = batch["model_ms"] + batch["critical_tool_ms"] + batch["gap_ms"] - batch["overlap_ms"]
    yield batch["wall_ms"] == parts, "wall time is model plus critical-path tool time plus gap"
    absent = records["q-missing-definitions"]["labels"]["definitions"]
    yield absent == "unavailable", "absent definitions read unavailable"
    same = records["q-mixed-old"]["tokens"] == records["q-mixed-new"]["tokens"]
    yield same, "both convention generations give the same components"
    evidence = records["q-first-evidence"]
    found = (evidence["first_evidence"], evidence["first_evidence_ms"])
    yield found == ("found", 2000), "first evidence ends at the first citing result"
    yield batch["failed_statements"] == 5, "each failed statement is counted"
    calls = records["q-non-generation"]["calls"]
    yield calls == 2, "an agent or embedding span that carries usage is no model call"


if __name__ == "__main__":
    raise SystemExit(main())
