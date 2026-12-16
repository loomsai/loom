"""A correction's change plan: the rules of its items, its bounds, its hash.

A correction that found something wrong is closed `awaiting_review` with a plan of 1 to
`MAX_ITEMS` items. An item revises one memory row at a named version and hash, adds a
row under a key that holds none, or revises a procedure's graph at a named digest, with
the proposed value, the citations it rests on and the references that support or
contradict it. A `revise` or an `add` of a definition names the namespace-wide row the
shared layer governs. The stored item keeps, in place of
each citation, a reference to the cited document revision
(`server.knowledge.domain.citation_pointer`): no quoted text. The plan's hash is what a
reviewer approves. An item may name the reports its change resolves: once an accept
published the items, each report gets a line, and the plan is `applied` only when every
item is published and every line is resolved or dismissed. No I/O here;
`server/knowledge/app/correction_plan.py` reads the targets, checks the citations and
builds the stored items, and `server/knowledge/app/corrections_apply.py` settles the
reports.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.knowledge.domain import citation_pointer
from server.knowledge.domain.corrections import (
    CorrectionRefused,
    check_ref,
    is_uuid,
    read_ref,
    split_ref,
)

# The result a correction is closed with when it ends in a plan.
RESULT = "awaiting_review"
# What `cancel` stores for a plan it rejects.
REJECTED = "rejected"
# What an accept stores: every item published and every report it names settled, some
# of that, or a plan whose target or source changed since it was written. `applied` and
# `stale` are final.
APPLIED = "applied"
PARTLY_APPLIED = "partly_applied"
STALE = "stale"
# An item's outcome: published, refused by the write path, or the reason a plan is stale.
ITEM_APPLIED = "applied"
ITEM_REFUSED = "refused"
ITEM_STALE = "stale"
# A report's line: resolved on the revision named, dismissed by someone meanwhile, or
# open with the code of what holds it.
REPORT_RESOLVED = "resolved"
REPORT_DISMISSED = "dismissed"
REPORT_OPEN = "open"
_SETTLED: frozenset[str] = frozenset({REPORT_RESOLVED, REPORT_DISMISSED})
# The quote check's reasons that say the cited revision is no longer what the author
# read. Any other reason of an unchecked citation says the reviewer's check read nothing.
_SOURCE_MOVED: frozenset[str] = frozenset({"superseded", "missing", "too_large"})

MAX_ITEMS = 10  # not a setting: the bound of one plan read whole
MAX_ITEM_REFS = 10  # not a setting: the bound of one item's list of references
MAX_REPORTS = 10  # not a setting: the reports one accept resolves inside its claim
ITEM_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
PROCEDURE = "procedure"
ACTIONS: tuple[str, ...] = ("revise", "add", PROCEDURE)
DEFINITION_TYPE = "definition"
PROCEDURE_TYPE = "procedural"
_DEFINITION_KEYS = "definition/"

_ITEM_NAME = re.compile(ITEM_NAME_PATTERN)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GRAPH_DIGEST = re.compile(r"[0-9a-f]{16}")
# What an item's target holds once stored, for both actions.
_IDENTITY = ("agent", "user_id", "session_id")


def _refused(item: str, message: str, reason: str = "") -> CorrectionRefused:
    """A refusal that names the item it is about."""
    return CorrectionRefused(f"item {item[:64]!r}: {message}", reason=reason, item=item[:64])


def target_key(item: Mapping[str, Any]) -> tuple[str, ...]:
    """What names the row an item changes: the memory id of a `revise`, the identity
    tuple and key of an `add` and of a `procedure`."""
    target = item["target"]
    if item["action"] == "revise":
        return ("revise", str(target["memory_id"]))
    return ("key", *(str(target[part]) for part in _IDENTITY), str(target["memory_key"]))


def _check_target(item: Mapping[str, Any]) -> None:
    name, target = item["item"], item["target"]
    if item["action"] == PROCEDURE:
        if target["memory_id"] or not target["memory_key"] or target["agent"] == "*":
            raise _refused(name, "a procedure item names the procedure's memory_key and one agent")
        if not _GRAPH_DIGEST.fullmatch(str(target["graph_digest"])):
            raise _refused(
                name, "a procedure item names graph_digest, the digest of the graph it revises"
            )
        if not isinstance(item["value"], Mapping):
            raise _refused(name, "a procedure item's value is the proposed graph, an object")
        return
    if item["action"] == "revise":
        if not is_uuid(str(target["memory_id"])):
            raise _refused(name, "a revise names the row's memory_id")
        if not _SHA256.fullmatch(str(target["content_sha256"])) or int(target["version"]) <= 0:
            raise _refused(
                name,
                "a revise names the version and content_sha256 the row was read at",
            )
        return
    if target["memory_id"] or not target["memory_key"]:
        raise _refused(name, "an add names a memory_key and no memory_id")
    if target["agent"] == "*":
        raise _refused(name, "an add names one agent, not '*'")
    check_type(name, target)


def is_definition(target: Mapping[str, Any]) -> bool:
    """Whether a target that passed `check_type` is the namespace-wide definition row
    the shared layer governs: its item is published by a promotion."""
    return bool(target["memory_type"] == DEFINITION_TYPE)


def check_type(item: str, target: Mapping[str, Any]) -> None:
    """Refuses the row a `revise` or an `add` does not change. `target` holds the row's
    type, key and identity. A procedure is changed by a `procedure` item. A definition
    is changed only as the row the shared layer governs: type `definition`, agent, user
    and session `-`, under its own `definition/` key; any other is refused with the
    promotion's own sentence."""
    memory_type, memory_key = str(target["memory_type"]), str(target["memory_key"])
    if memory_type == PROCEDURE_TYPE:
        raise _refused(
            item,
            "a procedure is changed by an item whose action is procedure",
            "type_not_supported",
        )
    under_prefix = memory_key.startswith(_DEFINITION_KEYS)
    if memory_type != DEFINITION_TYPE and not under_prefix:
        return
    if memory_type != DEFINITION_TYPE:
        why = "only a row of type definition is promoted under a definition/ key"
    elif any(target[part] != "-" for part in _IDENTITY):
        why = "a definition is promoted from its namespace-wide row: agent, user and session '-'"
    elif not under_prefix or memory_key == _DEFINITION_KEYS:
        why = "a definition is promoted under its own definition/ key"
    else:
        return
    raise _refused(item, why, "definition_scope")


def check_items(items: Sequence[Mapping[str, Any]], max_citations: int) -> None:
    """Refuses a plan that is not 1 to `MAX_ITEMS` items, each with a name of
    `ITEM_NAME_PATTERN` no other item has, an action, a target of the action's form no
    other item names, at most `MAX_ITEM_REFS` references of the record's six kinds in
    each list, and at most `max_citations` citations and `MAX_REPORTS` distinct reports
    to resolve over the whole plan. Each item is
    a mapping with `item`, `action`, `target`, `citations`, `conflicting`, `supports`
    and `resolves`."""
    if not 1 <= len(items) <= MAX_ITEMS:
        raise CorrectionRefused(f"a plan holds 1 to {MAX_ITEMS} items")
    names: set[str] = set()
    targets: set[tuple[str, ...]] = set()
    for item in items:
        name = str(item["item"])
        if not _ITEM_NAME.fullmatch(name):
            raise _refused(
                name,
                "a name is 1 to 64 letters, digits, '_', '.' and '-', and starts with a "
                "letter or a digit",
            )
        if name in names:
            raise _refused(name, "the name is used twice")
        names.add(name)
        if item["action"] not in ACTIONS:
            raise _refused(name, f"the action is one of {', '.join(ACTIONS)}")
        _check_target(item)
        if target_key(item) in targets:
            raise _refused(name, "another item names the same target", "duplicate_target")
        targets.add(target_key(item))
        for field in ("conflicting", "supports", "resolves"):
            if len(item[field]) > MAX_ITEM_REFS:
                raise _refused(name, f"{field} holds at most {MAX_ITEM_REFS}")
        for field in ("conflicting", "supports"):
            for ref in item[field]:
                try:
                    check_ref(ref, f"item {name!r}: {field} reference")
                except CorrectionRefused as refused:
                    refused.item = name
                    raise
    if sum(len(item["citations"]) for item in items) > max_citations:
        raise CorrectionRefused(
            f"a plan holds at most {max_citations} citations", reason="too_many_citations"
        )
    if len(named_reports(items)) > MAX_REPORTS:
        raise CorrectionRefused(
            f"a plan resolves at most {MAX_REPORTS} reports", reason="too_many_reports"
        )


def check_keys(keys: Iterable[str]) -> None:
    """Refuses cited addresses that alone are past what the plan's row stores, before
    any read."""
    if citation_pointer.oversized(keys):
        raise _references_too_large()


def _references_too_large() -> CorrectionRefused:
    return CorrectionRefused(
        f"the plan's citations take more than {citation_pointer.MAX_STORED_BYTES} bytes "
        "to keep; cite fewer documents or shorter addresses",
        reason="references_too_large",
    )


def check_namespaces(home: str, cited: Sequence[Sequence[str]], most: int) -> None:
    """Refuses a plan whose citations name more than `most` namespaces, the
    correction's own (`home`) included. `cited` holds, per item, the resolved namespace
    of each citation."""
    if len({home, *(namespace for of_item in cited for namespace in of_item)}) > most:
        raise CorrectionRefused(
            f"a plan's citations name at most {most} namespaces, the correction's included",
            reason="too_many_namespaces",
        )


def supported(references: Sequence[Mapping[str, Any]], supports: Sequence[str]) -> bool:
    """Whether an item rests on evidence: a citation that read `found`, which left a
    token on one of its `references`, or a report among `supports`. A run, a
    reflection, a gap, a memory and a document are hypotheses: they are recorded and
    never suffice."""
    return any(r["recheck"] for r in references) or any(
        split_ref(ref)[0] == "report" for ref in supports
    )


def check_supported(
    item: str, references: Sequence[Mapping[str, Any]], supports: Sequence[str]
) -> None:
    if not supported(references, supports):
        raise _refused(
            item,
            "needs a citation whose quote is in the cited revision, or a report among its supports",
            "unsupported",
        )


def report_ids(refs: Sequence[str]) -> list[str]:
    """The report ids among references, in order."""
    return [ident for kind, ident in map(split_ref, refs) if kind == "report"]


def named_reports(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """The distinct reports the items resolve, in the order they are first named."""
    return list(dict.fromkeys(str(ident) for item in items for ident in item["resolves"]))


def listing(items: Sequence[Mapping[str, Any]], report_id: str) -> list[str]:
    """The names of the items that list `report_id` in `resolves`, in plan order."""
    return [str(item["item"]) for item in items if report_id in item["resolves"]]


def publishing_item(
    report: Mapping[str, Any], items: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The item of a plan whose publication fixes what `report` says, None when the plan
    holds none. `report` is a stored report; each of `items` holds its stored target. A
    report on a memory row is fixed by the `revise` or `procedure` item that revises
    that row, named by its identity tuple and key. A report with no target is fixed by
    the first `add` item that lists it and writes a row every reader of the namespace is
    served: the report record names such a row only. A report on a document is fixed by
    no item."""
    if report["target_kind"] == "memory":
        named = (*(report[part] for part in _IDENTITY), report["target_key"])
        for item in items:
            target = item["target"]
            at = (*(target[part] for part in _IDENTITY), target["memory_key"])
            if item["action"] != "add" and named == at:
                return item
        return None
    if report["target_kind"]:
        return None
    for item in items:
        if (
            item["action"] == "add"
            and report["report_id"] in item["resolves"]
            and readers(item["target"]) == "namespace"
        ):
            return item
    return None


def refuse_unresolved(item: str) -> CorrectionRefused:
    return _refused(
        item,
        "resolves names a report that is not among the correction's inputs or the item's "
        "supports, or that no item of this plan fixes: a report on a memory row needs the "
        "revise or procedure item that revises it, and a report with no target an add "
        "item for the whole namespace that lists it",
        "report_not_resolved_by_plan",
    )


def stored_item(
    item: Mapping[str, Any], target: Mapping[str, Any], references: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """An item as the plan stores it: `target` as the server read it and the
    `references` in place of the citations."""
    return {
        "item": item["item"],
        "action": item["action"],
        "target": dict(target),
        "value": item["value"],
        "citations": [dict(r) for r in references],
        "conflicting": list(item["conflicting"]),
        "supports": list(item["supports"]),
        "resolves": list(item["resolves"]),
    }


def canonical(items: Sequence[Mapping[str, Any]]) -> str:
    """The text the plan is stored as and hashed over: JSON with sorted keys and no
    spaces, the items in their order. Refuses a value that holds text which is not
    UTF-8, and references past what one row stores."""
    text = json.dumps(list(items), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise CorrectionRefused("a value holds text that is not UTF-8") from None
    held = json.dumps(
        [r for item in items for r in item["citations"]],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if len(held.encode("utf-8")) > citation_pointer.MAX_STORED_BYTES:
        raise _references_too_large()
    return text


def plan_sha256(text: str) -> str:
    """The plan's hash: SHA-256, in hex, of the UTF-8 bytes of its `canonical` text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stored_items(plan: str) -> list[dict[str, Any]]:
    """The items of a stored `plan` column; none for a correction with no plan."""
    items: list[dict[str, Any]] = json.loads(plan) if plan else []
    return items


def references(item: Mapping[str, Any], namespace: str) -> list[dict[str, Any]]:
    """The references a stored item holds, each held as untrusted text to the form the
    reference builder reads; none for an item that cites nothing or holds another shape.
    Their size was held by `canonical` on the text the row stores."""
    return citation_pointer.listed(item.get("citations"), namespace)


def _cited(references: Sequence[Mapping[str, Any]]) -> set[tuple[str, str, int]]:
    return {(str(r["namespace"]), str(r["key"]), int(r["version"])) for r in references}


def _asked_target(item: Mapping[str, Any]) -> tuple[Any, ...]:
    """What a request states of its target: for a `revise` the id, version and hash;
    for an `add` the identity, key and type; for a `procedure` the identity, key and
    digest."""
    target = item["target"]
    if item["action"] == "revise":
        return (target["memory_id"], int(target["version"]), target["content_sha256"])
    named = (*(target[part] for part in _IDENTITY), target["memory_key"])
    if item["action"] == PROCEDURE:
        return (*named, target["graph_digest"])
    return (*named, target["memory_type"])


def same_plan(
    stored: Sequence[Mapping[str, Any]],
    asked: Sequence[Mapping[str, Any]],
    cited: Sequence[Sequence[tuple[str, str, int]]],
) -> bool:
    """Whether `asked`, a plan as its request states it, is the plan `stored`: the item
    names, actions, targets, values, `conflicting`, `supports` and `resolves` in order,
    and per item the set of cited `(namespace, key, version)`, which `cited` holds for
    the request."""
    if len(stored) != len(asked):
        return False
    for kept, item, named in zip(stored, asked, cited, strict=True):
        fields = ("item", "action", "value", "conflicting", "supports", "resolves")
        if any(kept[f] != item[f] for f in fields):
            return False
        if _asked_target(kept) != _asked_target(item) or _cited(kept["citations"]) != set(named):
            return False
    return True


def readers(target: Mapping[str, Any]) -> str:
    """Who reads the row an item changes: `namespace` for a row of the namespace-wide
    scope, `user` for one stored for a user or a session."""
    shared = target["user_id"] == "-" and target["session_id"] == "-"
    return "namespace" if shared else "user"


def named_refs(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """Every supporting and conflicting reference of the items as it is read: a
    document without its `@<revision>`."""
    return [read_ref(ref)[0] for item in items for ref in (*item["supports"], *item["conflicting"])]


def moved_target(item: Mapping[str, Any], head: Mapping[str, Any] | None) -> str:
    """Why the row an item changes is no longer what the plan was written against, ''
    when it still is. `head` is the served row at the item's key under exactly the
    item's identity, with its `version` and `content_sha256`, None when there is none;
    for a `procedure` it holds `graph_digest`, the digest of the graph the procedure
    serves, and is None when the key holds no procedure. A `revise` needs the row at
    the item's version and hash (`target_changed`); an `add` needs the key free
    (`key_holds_row`) and no empty user or session in its target (`target_changed`); a
    `procedure` needs the procedure (`target_not_found`) serving the graph of the item's
    digest (`target_changed`)."""
    target = item["target"]
    if item["value"] is None:
        # A redacted item holds no text to publish.
        return "target_changed"
    if item["action"] == PROCEDURE:
        if head is None:
            return "target_not_found"
        return "" if head["graph_digest"] == target["graph_digest"] else "target_changed"
    if item["action"] == "add":
        # Stored with an empty user or session: checked as one user's row, written under `-`.
        if "" in (target["user_id"], target["session_id"]):
            return "target_changed"
        return "" if head is None else "key_holds_row"
    at = None if head is None else (int(head["version"]), head["content_sha256"])
    return "" if at == (int(target["version"]), target["content_sha256"]) else "target_changed"


def citation_blocks(verdict: str, reason: str) -> tuple[str, str]:
    """What one stored citation, checked again for the reviewer, does to an accept:
    `("", "")` when it reads `found`; `("stale", <reason>)` when the cited revision
    was edited, is gone, is past the check's size or no longer holds the quote;
    `("over_budget", "")` when the check ran out of budget; `("unreadable", "")` for
    every other answer: the reviewer's check read nothing, so nothing is published."""
    if verdict == "found":
        return "", ""
    if verdict == "not_in_cited_revision":
        return ITEM_STALE, verdict
    if reason in _SOURCE_MOVED:
        return ITEM_STALE, reason
    return ("over_budget", "") if reason == "over_budget" else ("unreadable", "")


def stale_reason(
    item: Mapping[str, Any],
    head: Mapping[str, Any] | None,
    checks: Sequence[tuple[str, str]],
) -> str:
    """Why an item makes its plan stale, '' when it does not: its target moved, else
    the first of its citations (`checks`, each a verdict and a reason) that reads as a
    changed source."""
    moved = moved_target(item, head)
    if moved:
        return moved
    for verdict, reason in checks:
        kind, why = citation_blocks(verdict, reason)
        if kind == ITEM_STALE:
            return why
    return ""


def outcome(
    item: str,
    state: str,
    *,
    memory_id: str = "",
    version: int = 0,
    content_sha256: str = "",
    code: str = "",
    reason: str = "",
    **published: Any,
) -> dict[str, Any]:
    """One item's outcome as the row stores it: `applied` with the published row's id,
    version and hash; `refused` with the write's code and its reason when it has one;
    `stale` with the reason. `published` holds what an applied definition item adds
    (`promoted`, `promotion_event`) and what an applied procedure item states
    (`memory_key`, `revision`, `digest`, `under_test`)."""
    return {
        "item": item,
        "state": state,
        "memory_id": memory_id,
        "version": int(version),
        "content_sha256": content_sha256,
        "code": code,
        "reason": reason,
        **published,
    }


def report_line(
    report_id: str, state: str, *, resolution_revision: str = "", reason: str = "", item: str = ""
) -> dict[str, Any]:
    """One report's line as the row stores it beside the items' outcomes: `resolved`
    with the revision, in decimal text as the report serves it; `dismissed`; or `open`
    with the code of what holds it and, for `item_refused`, the item. It holds ids, a
    number and a code, never a refusal's words."""
    return {
        "report_id": report_id,
        "state": state,
        "resolution_revision": resolution_revision,
        "reason": reason,
        "item": item,
    }


def item_outcomes(outcomes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The items' outcomes among what the `outcomes` column holds, in plan order."""
    return [dict(o) for o in outcomes if "report_id" not in o]


def report_lines(outcomes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The reports' lines among what the `outcomes` column holds, in the order the
    plan first names each report."""
    return [dict(o) for o in outcomes if "report_id" in o]


def with_lines(
    outcomes: Sequence[Mapping[str, Any]], lines: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """`outcomes` with `lines` in place of the report lines it held, after the items'
    outcomes."""
    return [*item_outcomes(outcomes), *(dict(line) for line in lines)]


def with_outcome(
    outcomes: Sequence[Mapping[str, Any]], new: Mapping[str, Any], order: Sequence[str]
) -> list[dict[str, Any]]:
    """`outcomes` with `new` in place of the item's earlier outcome, in the plan's
    order of item names (`order`), then the report lines as they were."""
    kept = [*(o for o in item_outcomes(outcomes) if o["item"] != new["item"]), dict(new)]
    return [*sorted(kept, key=lambda o: order.index(o["item"])), *report_lines(outcomes)]


def applied_names(outcomes: Sequence[Mapping[str, Any]]) -> set[str]:
    """The names of the items `outcomes` records as published."""
    return {str(o["item"]) for o in item_outcomes(outcomes) if o["state"] == ITEM_APPLIED}


def unapplied(names: Sequence[str], outcomes: Sequence[Mapping[str, Any]]) -> str:
    """The first of the items `names` that `outcomes` does not record as published,
    '' when each is."""
    done = applied_names(outcomes)
    return next((name for name in names if name not in done), "")


def settled(line: Mapping[str, Any]) -> bool:
    """Whether a report's line is final: the report is resolved or dismissed."""
    return line["state"] in _SETTLED


def revision_reason(serving: str | None, proposed: str, *, under_test: bool) -> str:
    """Why a report on a procedure stays open after its item was published, '' when
    the revision is accepted. `serving` is the digest of the graph the procedure serves
    now, None when the key holds no procedure; `proposed` is the digest of the item's
    graph. Another graph is `revision_replaced`: the evaluation restored the graph
    before, or someone revised the procedure since. The item's graph while its revision
    is under test is `under_test`: it may still be restored."""
    if serving != proposed:
        return "revision_replaced"
    return "under_test" if under_test else ""


def resolve_refusal(status: int, code: str, reason: str) -> str:
    """The code a report's line keeps for a resolve the report record did not make: the
    record's own reason code when it refused the resolution with one (a 422
    `VALIDATION_FAILED` that names a `reason`), `resolve_failed` for anything else."""
    return reason if (status, code) == (422, "VALIDATION_FAILED") and reason else "resolve_failed"


def plan_state_after(
    items: int, outcomes: Sequence[Mapping[str, Any]], reports: Sequence[str]
) -> tuple[str, int]:
    """(the plan's state, the number of applied items) once an accept stored
    `outcomes` for a plan of `items` items that names `reports`: `stale` when any item
    is; `applied` when every item is published and every named report has a settled
    line; `partly_applied` when some item is published; and `awaiting_review` with the
    refusals listed when none is."""
    done = len(applied_names(outcomes))
    if any(o["state"] == ITEM_STALE for o in item_outcomes(outcomes)):
        return STALE, done
    closed = {line["report_id"] for line in report_lines(outcomes) if settled(line)}
    if done >= items and all(report in closed for report in reports):
        return APPLIED, done
    return (PARTLY_APPLIED if done else RESULT), done


def without_value(plan: str, item: str) -> str:
    """The stored `plan` with the value of `item` set to null and the item marked
    `redacted`, in the plan's canonical form."""
    items = stored_items(plan)
    for held in items:
        if held["item"] == item:
            held["value"] = None
            held["redacted"] = True
    return json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def item_named(plan: str, item: str) -> dict[str, Any] | None:
    """The stored item of `plan` named `item`, or None."""
    return next((held for held in stored_items(plan) if held["item"] == item), None)
