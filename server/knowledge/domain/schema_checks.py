"""Schema checks: what a definition declares about a registered source.

A check is evidence about a source, kept beside the content it was written for. It
names the databases, tables, columns and types a shared memory or a document depends
on, as its maintainer wrote them: no model reads or extends the list. A check changes
no belief: no read, rank, expiry or pin path of the content reads one.

This module holds the vocabulary a row stores, the rules a declaration passes and the
judgement of a run: what a source's grants and metadata say of each declared object.
The values of `target_kind`, `event`, `outcome` and `reason` are plain strings in the
table, so a value a later build adds needs no column change; a row whose event a build
does not know is skipped by every read, and an outcome it does not know is no state.
A finding is a word inside `evidence`, and a result that holds one a build does not
know is left out of the results a read serves.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args

from server.core.errors import ValidationError
from server.memory.domain.stewardship import Head
from server.tracker.domain.contract import family_ok, unwrap

TargetKind = Literal["memory", "document"]
# What a run answers. `passed`: every declared object is granted, present and of its
# declared type. `drift`: a declared table or column is gone, or a type changed.
# `unable`: the run could not judge, and `reason` says why.
Outcome = Literal["passed", "drift", "unable"]
Reason = Literal[
    "source_unavailable", "access_refused", "grants_unreadable", "timeout", "source_removed"
]
Finding = Literal["not_granted", "table_missing", "column_missing", "type_changed"]
# What a read says of an attached check. `missing`: the target holds no content a check
# can bind. `out_of_date`: the definition was written for other content than the
# target holds. Else the outcome of the target's newest result when that result is of
# the content the target holds and of the attached definition, and `never_run`
# otherwise.
State = Literal["missing", "out_of_date", "never_run", "passed", "drift", "unable"]

TARGET_KINDS: tuple[TargetKind, ...] = get_args(TargetKind)
OUTCOMES: tuple[Outcome, ...] = get_args(Outcome)
REASONS: tuple[Reason, ...] = get_args(Reason)
FINDINGS: tuple[Finding, ...] = get_args(Finding)
_DRIFT: frozenset[str] = frozenset({"table_missing", "column_missing", "type_changed"})

DEFINE = "define"
REMOVE = "remove"
RESULT = "result"

# not a setting: it bounds the results one target stores, 8,640 a day.
MIN_RUN_INTERVAL_S = 10

# not a setting: the wire model carries the bound, so every SDK validates the same count.
MAX_OBJECTS = 200
# not a setting: one run reads each declared table's columns, so the bound is the run's.
MAX_TABLES = 20
# not a setting: one request reads a namespace's attached checks, so the bound is the list's.
MAX_CHECKS = 500
# not a setting: a declared type is a family, an exact type or '', and longer text is none.
TYPE_MAX_CHARS = 128
# An identifier that needs no quoting, 128 characters at most: a name with a backtick,
# a dot or a space is refused, so a declared name is never read as two.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def plain_name(name: str) -> bool:
    """Whether `name` is an identifier a declaration may hold."""
    return _NAME.fullmatch(name) is not None


def writer_lease_name(org: str) -> str:
    """The durable write fence every schema-check write and both erasers of the table
    take."""
    return f"schema_checks.writer/{org}"


@dataclass(frozen=True, order=True)
class DeclaredObject:
    """One column a definition depends on. `type` is '' (the column must exist), a type
    family or an exact type, stored without a `Nullable` or `LowCardinality` wrapper."""

    database: str
    table: str
    column: str
    type: str = ""


def canonical(
    objects: Sequence[tuple[str, str, str, str]], allowed_databases: Collection[str]
) -> list[DeclaredObject]:
    """The declaration as it is stored: every entry checked, its type stripped and
    unwrapped, the list sorted by (database, table, column), so the same objects sent
    in another order are one definition. Each refusal names the entry and the field."""
    if len(objects) > MAX_OBJECTS:
        raise ValidationError(f"objects: at most {MAX_OBJECTS} entries")
    out: list[DeclaredObject] = []
    seen: set[tuple[str, str, str]] = set()
    tables: set[tuple[str, str]] = set()
    for i, (database, table, column, declared) in enumerate(objects):
        for field, name in (("database", database), ("table", table), ("column", column)):
            if not plain_name(name):
                raise ValidationError(
                    f"objects[{i}].{field}: a name is a letter or an underscore, then up "
                    "to 127 letters, digits or underscores"
                )
        if database not in allowed_databases:
            raise ValidationError(
                f"objects[{i}].database: {database} is not a database of the source"
            )
        if (database, table, column) in seen:
            raise ValidationError(
                f"objects[{i}].column: {database}.{table}.{column} is declared twice"
            )
        seen.add((database, table, column))
        tables.add((database, table))
        if len(tables) > MAX_TABLES:
            raise ValidationError(f"objects[{i}].table: at most {MAX_TABLES} tables in one check")
        if len(declared) > TYPE_MAX_CHARS:
            raise ValidationError(f"objects[{i}].type: at most {TYPE_MAX_CHARS} characters")
        out.append(DeclaredObject(database, table, column, unwrap(declared)))
    return sorted(out)


def encode(objects: Sequence[DeclaredObject]) -> str:
    """The stored text of a canonical declaration: compact JSON, the keys `database`,
    `table`, `column`, `type` in that order. Two equal declarations store equal text."""
    return json.dumps(
        [
            {"database": o.database, "table": o.table, "column": o.column, "type": o.type}
            for o in objects
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def tables_in(
    objects: Sequence[DeclaredObject], allowlist: Collection[str]
) -> dict[tuple[str, str], list[str]]:
    """The declared columns of each declared (database, table) whose database is in
    `allowlist`: what one run asks a source about."""
    tables: dict[tuple[str, str], list[str]] = {}
    for o in sorted(objects):
        if o.database in allowlist:
            tables.setdefault((o.database, o.table), []).append(o.column)
    return tables


def run_claim_name(org: str, namespace: str, target: tuple[str, str, str]) -> str:
    """The claim one run of a target holds. The target is hashed: a document's
    `source_uri` can be long and hold any character."""
    digest = hashlib.sha256(json.dumps(list(target)).encode()).hexdigest()[:32]
    return f"schema_checks.run/{org}/{namespace}/{digest}"


def known(result: Mapping[str, Any]) -> bool:
    """Whether this build can serve the result: an outcome or a reason a newer build
    wrote is no value of the wire model, so such a result is neither served nor a
    state."""
    return result["outcome"] in OUTCOMES and result["reason"] in ("", *REASONS)


def state_of(
    head: Head,
    definition_sha256: str,
    definition_id: str = "",
    result: Mapping[str, Any] | None = None,
) -> State:
    """The state of an attached check from its target's live head, the content hash and
    id of its definition, and the target's newest result. A head with no hash to bind
    is `missing`: the target was deleted or superseded, it is one user's, it is a
    document stored without a content hash, or it is a memory whose hash is withheld.
    A result of other content or of another definition is history, and a result whose
    outcome or reason this build does not know is no state, as it is no served result.
    Derived on every read and stored nowhere."""
    if head.unavailable is not None:
        return "missing"
    if head.content_sha256 != definition_sha256:
        return "out_of_date"
    if (
        result is not None
        and known(result)
        and result["target_sha256"] == head.content_sha256
        and str(result["definition_id"]) == definition_id
    ):
        return cast("State", result["outcome"])
    return "never_run"


@dataclass(frozen=True)
class SourceRead:
    """What one read of a source answered. `failed` is the reason the read could not
    finish, or ''. `granted`: the declared tables whose every declared column the
    credential may read. `tables`: the granted tables the source holds. `columns`: the
    live type of each declared column found."""

    failed: str = ""
    granted: frozenset[tuple[str, str]] = frozenset()
    tables: frozenset[tuple[str, str]] = frozenset()
    columns: Mapping[tuple[str, str, str], str] = dataclasses.field(default_factory=dict)


@dataclass(frozen=True)
class Evaluation:
    """The judgement of one run. `reason` is '' unless the outcome is `unable`;
    `findings` are the declared objects that are not as declared, sorted by database,
    table and column; `ok_count` counts the rest."""

    outcome: Outcome
    reason: str = ""
    findings: list[dict[str, str]] = dataclasses.field(default_factory=list)
    ok_count: int = 0


def evaluate(
    objects: Sequence[DeclaredObject],
    live: bool,
    allowlist: Collection[str],
    read: SourceRead,
) -> Evaluation:
    """The outcome of a run. With no live registration, or a read that failed, the run
    is `unable` and judges no object: a partial list would read as a judgement. Else
    each declared object gets the first finding that applies, and drift on a table the
    grants cover is reported beside a refused table."""
    if not live:
        return Evaluation("unable", "source_removed")
    if read.failed:
        return Evaluation("unable", read.failed)
    findings: list[dict[str, str]] = []
    for o in sorted(objects):
        table = (o.database, o.table)
        live_type = read.columns.get((o.database, o.table, o.column))
        found = ""
        if o.database not in allowlist or table not in read.granted:
            found = "not_granted"
        elif table not in read.tables:
            found = "table_missing"
        elif live_type is None:
            found = "column_missing"
        elif o.type and not family_ok(o.type, live_type):
            found = "type_changed"
        if found:
            findings.append(
                {
                    "database": o.database,
                    "table": o.table,
                    "column": o.column,
                    "finding": found,
                    "expected": o.type,
                    "live_type": (live_type or "")[:TYPE_MAX_CHARS]
                    if found == "type_changed"
                    else "",
                }
            )
    ok_count = len(objects) - len(findings)
    if any(f["finding"] in _DRIFT for f in findings):
        return Evaluation("drift", "", findings, ok_count)
    if findings:
        return Evaluation("unable", "access_refused", findings, ok_count)
    return Evaluation("passed", "", findings, ok_count)
