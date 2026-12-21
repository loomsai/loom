"""The rules of a regression suite: what a revision may hold, which origins a case
keeps, the canonical form its cases are stored and compared in, and which suite covers
a memory key. Pure: the handlers in server/knowledge/app/suites.py read and write.

A case is a plain dict with the keys of the wire model `SuiteCase`."""

from __future__ import annotations

import json
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.core.errors import ValidationError

Case = dict[str, Any]

# Suites a namespace holds, retired ones included.
MAX_SUITES = 200  # not a setting: the list op and the overlap check read every head
# Distinct namespaces the origins of one revision name: a read checks the caller's role
# on each.
MAX_ORIGIN_NAMESPACES = 16  # not a setting: the bound on a read's role checks
# Case ids the server issues for drafts start with this; a publish introduces one only
# by taking a pending draft.
DRAFT_PREFIX = "draft-"
# Pending drafts a suite holds before `add_draft` is refused. The check and the insert
# are two statements under no claim, so drafts filed at once pass it by at most the
# write bucket's burst.
MAX_PENDING_DRAFTS = 200  # not a setting: `get` serves every pending draft in one answer
# A report an origin names is stored in the run id's place, under this prefix: a build
# that knows only runs keeps the entry through its own publish. No run id takes it.
REPORT_PREFIX = "report:"
# The two columns of a suite's head that select what the suite covers, by the kind a
# result set is about (`target_kind` of loom.knowledge_suite_results): memory keys, or
# documents by address.
_SELECTION_COLUMNS = {
    "memory": ("memory_keys", "memory_key_prefixes"),
    "document": ("source_uris", "source_uri_prefixes"),
}
# Each ClickHouse table of the suites and the Postgres table that holds its rows under the
# Postgres authority (schemas/pg_migrations/037_suites.sql).
PG_TABLES = {
    "loom.knowledge_suites": "loom.suite_revisions",
    "loom.knowledge_suite_results": "loom.suite_result_sets",
    "loom.knowledge_suite_drafts": "loom.suite_drafts",
}


def selection(values: Iterable[str]) -> list[str]:
    """The keys or prefixes of a selection as they are stored and compared: each once,
    sorted."""
    return sorted(set(values))


def requirement_change(
    was: bool,
    required: bool,
    keys: tuple[Sequence[str], Sequence[str]],
    prefixes: tuple[Sequence[str], Sequence[str]],
    case_ids: tuple[Sequence[str], Sequence[str]],
    *,
    addresses: tuple[Sequence[str], Sequence[str]],
    address_prefixes: tuple[Sequence[str], Sequence[str]],
) -> dict[str, Any] | None:
    """What a publish records about its suite's requirement, None when it records
    nothing. `was` and `required` are the requirement before and after; each of `keys`,
    `prefixes`, `case_ids`, `addresses` and `address_prefixes` is the list in force
    before the publish and the one after it. A record is due when the requirement
    changes, and when a required suite loses a key, a key prefix, a document address,
    an address prefix or a case: each lets through a write the suite held. It names the
    keys, the addresses and the prefixes and counts the cases: a case id can say what
    its case checks, and every reader of the namespace reads the audit log."""
    gone = [
        sorted(set(before) - set(after))
        for before, after in (keys, prefixes, case_ids, addresses, address_prefixes)
    ]
    if required == was and not (was and any(gone)):
        return None
    return {
        "required_before": was,
        "required": required,
        "keys_removed": gone[0],
        "prefixes_removed": gone[1],
        "addresses_removed": gone[3],
        "address_prefixes_removed": gone[4],
        "cases_removed": len(gone[2]),
    }


def check_case(case: Case, label: str) -> None:
    """Refuse a case no revision may hold, naming it by `label` and the field: the rules
    between a case's kind and its fields, the same for a published case and a draft."""
    kind = case["kind"]
    if kind == "expect" and not case["expectation"].strip():
        raise ValidationError(f"{label}: kind 'expect' needs `expectation`")
    if kind == "must_not_state" and not case["withdrawn"].strip():
        raise ValidationError(f"{label}: kind 'must_not_state' needs `withdrawn`")
    if kind != "must_not_state" and case["withdrawn"]:
        raise ValidationError(
            f"{label}: `withdrawn` belongs to kind 'must_not_state', not {kind!r}"
        )


def check_cases(cases: Sequence[Case]) -> None:
    """Refuse cases no revision may hold, naming the case id and the field."""
    seen: set[str] = set()
    for case in cases:
        case_id = case["case_id"]
        if case_id in seen:
            raise ValidationError(f"case {case_id!r}: `case_id` appears twice in `cases`")
        seen.add(case_id)
        check_case(case, f"case {case_id!r}")


def check_coverage(expected_revision: int, covers: bool, cases: Sequence[Case]) -> None:
    """Refuse a revision whose selections and cases do not fit. `covers` says whether a
    key, a key prefix, a document address or an address prefix is in force after the
    publish: a new suite covers something, and a suite that covers something holds a
    case."""
    if not covers and expected_revision == 0:
        raise ValidationError(
            "a new suite covers a memory key or a document: every selection is empty"
        )
    if covers and not cases:
        raise ValidationError(
            "a suite that covers a memory key or a document holds a case: `cases` is empty"
        )


def _pair(origin: dict[str, Any]) -> tuple[str, str]:
    return str(origin["namespace"]), str(origin["run_id"])


def sent_pair(origin: dict[str, Any], label: str) -> tuple[str, str]:
    """The stored pair of an origin entry as a request sent it, naming the case by
    `label` in a refusal. An entry names a run or a report, and a report is stored in
    the run id's place under `REPORT_PREFIX`."""
    run_id, report_id = str(origin.get("run_id") or ""), str(origin.get("report_id") or "")
    if bool(run_id) == bool(report_id):
        raise ValidationError(
            f"{label}: an `origin` entry names a run (`run_id`) or a report (`report_id`), "
            "exactly one; leave an entry out to keep the stored one"
        )
    if run_id.startswith(REPORT_PREFIX):
        raise ValidationError(f"{label}: a `run_id` cannot start with `{REPORT_PREFIX}`")
    return str(origin["namespace"]), run_id or REPORT_PREFIX + report_id


def stored_origin(origin: Iterable[dict[str, Any]], label: str) -> list[dict[str, str]]:
    """An origin as it is stored: each run and each report once, sorted. No `report_id`
    key is stored: a build that reads only `namespace` and `run_id` keeps the entry."""
    pairs = sorted({sent_pair(o, label) for o in origin})
    return [{"namespace": ns, "run_id": run_id} for ns, run_id in pairs]


def served_entry(pair: tuple[str, str]) -> dict[str, str]:
    """A stored pair as a read serves it: a run under `run_id`, a report under
    `report_id`, the other field empty."""
    namespace, stored = pair
    if stored.startswith(REPORT_PREFIX):
        return {
            "namespace": namespace,
            "run_id": "",
            "report_id": stored.removeprefix(REPORT_PREFIX),
        }
    return {"namespace": namespace, "run_id": stored, "report_id": ""}


def with_stored_origins(
    cases: Sequence[Case], head_cases: Sequence[Case], drafts: Sequence[Case] = ()
) -> list[Case]:
    """The cases as the next revision stores them, sorted by id. A case the head holds
    keeps the origin it was stored with, and a case that takes the id of one of `drafts`
    (pending drafts of the suite) keeps the origin its drafter stored: an entry the body
    leaves out stays, and one the stored origin lacks is refused. Any other new case
    takes the body's origin, and its id cannot take the prefix kept for drafts."""
    stored = {case["case_id"]: case["origin"] for case in (*drafts, *head_cases)}
    out: list[Case] = []
    for case in sorted(cases, key=lambda case: str(case["case_id"])):
        case_id = case["case_id"]
        kept = stored.get(case_id)
        label = f"case {case_id!r}"
        if kept is None:
            if case_id.startswith(DRAFT_PREFIX):
                raise ValidationError(
                    f"case {case_id!r}: a new `case_id` cannot start with {DRAFT_PREFIX!r} "
                    "unless it is the id of a pending draft of this suite"
                )
            kept = stored_origin(case["origin"], label)
        elif not {sent_pair(o, label) for o in case["origin"]} <= {_pair(o) for o in kept}:
            raise ValidationError(
                f"{label}: `origin` is set when a case is drafted or first published and "
                "takes no new entry"
            )
        out.append({**case, "origin": kept})
    return out


def check_origin_namespaces(cases: Sequence[Case]) -> None:
    namespaces = {str(o["namespace"]) for case in cases for o in case["origin"]}
    if len(namespaces) > MAX_ORIGIN_NAMESPACES:
        raise ValidationError(
            f"`origin` names {len(namespaces)} namespaces across `cases`; a revision takes "
            f"at most {MAX_ORIGIN_NAMESPACES}"
        )


def _compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical(cases: Sequence[Case]) -> str:
    """The cases as stored: JSON sorted by case id, with sorted keys and no spaces, so
    one set of cases has one text."""
    return _compact(sorted(cases, key=lambda case: str(case["case_id"])))


def canonical_case(case: Case) -> str:
    """One case as a draft row stores it: JSON with sorted keys and no spaces."""
    return _compact(case)


def parse_cases(document: str) -> list[Case]:
    """The cases of a stored revision."""
    cases: list[Case] = json.loads(document)
    return cases


def parse_case(content: str) -> Case:
    """One case stored as its own JSON: a draft's, or a revision's pinned case as its id
    and pins alone."""
    case: Case = json.loads(content)
    return case


def kind_counts(kinds: Iterable[str]) -> dict[str, int]:
    """Cases by kind, for a listing that reads no case."""
    return dict(sorted(Counter(str(kind) for kind in kinds).items()))


@dataclass(frozen=True)
class Coverage:
    """Which suite covers a memory key, over the current revisions of a namespace's
    suites: the exact keys, the prefixes, and the prefixes' distinct lengths. Document
    addresses are a second space matched the same way: a coverage holds keys or
    addresses, never both."""

    keys: dict[str, str]
    prefixes: dict[str, str]
    lengths: tuple[int, ...]

    def suite_for(self, key: str) -> str | None:
        """The suite that covers `key`, by its exact key or by a prefix of it."""
        suite = self.keys.get(key)
        if suite is not None:
            return suite
        for n in self.lengths:
            if n > len(key):
                break
            suite = self.prefixes.get(key[:n])
            if suite is not None:
                return suite
        return None


def coverage(heads: Iterable[tuple[str, Sequence[str], Sequence[str]]]) -> Coverage:
    """The coverage of `(suite, memory_keys, memory_key_prefixes)` heads, or of
    `(suite, source_uris, source_uri_prefixes)` heads for documents."""
    keys: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    for suite, memory_keys, memory_key_prefixes in heads:
        keys.update(dict.fromkeys(memory_keys, suite))
        prefixes.update(dict.fromkeys(memory_key_prefixes, suite))
    return Coverage(keys, prefixes, tuple(sorted({len(p) for p in prefixes})))


def coverage_of(heads: Iterable[Mapping[str, Any]], kind: str) -> Coverage:
    """The coverage of suite heads as the store reads them, over the selection of
    `kind`: `memory` for keys, `document` for addresses."""
    exact, prefixes = _SELECTION_COLUMNS[kind]
    return coverage((h["suite"], h[exact], h[prefixes]) for h in heads)


def overlap(
    others: Coverage, keys: Sequence[str], prefixes: Sequence[str]
) -> tuple[str, str] | None:
    """The first key or prefix of a selection that a suite in `others` also covers,
    with that suite; None when the selection shares no key with them. Two prefixes
    overlap when one starts with the other."""
    for key in keys:
        suite = others.suite_for(key)
        if suite is not None:
            return key, suite
    entries = sorted([*others.keys, *others.prefixes]) if prefixes else []
    for prefix in prefixes:
        # Another suite's key equal to the prefix, or its prefix this one starts with.
        suite = others.suite_for(prefix)
        if suite is not None:
            return prefix, suite
        # Another suite's key or prefix that starts with this one sorts right after it.
        at = bisect_left(entries, prefix)
        if at < len(entries) and entries[at].startswith(prefix):
            entry = entries[at]
            return prefix, others.keys.get(entry) or others.prefixes[entry]
    return None
