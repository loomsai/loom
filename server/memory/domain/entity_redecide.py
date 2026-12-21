"""The one-time pass's pure parts: where it stands (its cursor), the repair groups and the
test that re-derives a link's endpoint, and what the sweep writes for one map page.

The pass (`server.memory.app.entity_redecide`) walks every namespace three times, step
by step across the deployment: keys every stored name, repairs the graph rows written
under joins the map no longer agrees with (judged on the untouched map), then sweeps
the map: flattens chains, heals the joins the identifier gate refuses and joins
spelling variants."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from itertools import combinations
from typing import Any, Final

from server.memory.domain.entity_identity import Facts, names_in_text, star, walk_end
from server.memory.domain.graph_quality import identifier_mismatch

WORKER: Final = "entity_redecide"
# The actor of the rows the pass writes in `loom.entity_decisions`.
ACTOR: Final = "system:entity-redecide"
STEPS: Final = ("keys", "repair", "sweep")
# The places inside a namespace, in walk order: "" is a step's first (the keys walk, the
# repair's edge links, the flatten), "variants" the sweep's second phase.
TABLES: Final = ("", "edges", "triples", "memory", "variants")

# not a setting: map rows and residue keys one read pages
PAGE: Final = 1000
# not a setting: hops the flatten follows; reads follow `entity_identity.HOPS`
SWEEP_HOPS: Final = 64
# not a setting: memory ids one repair page reads every link of
LINK_PAGE_IDS: Final = 200
# not a setting: the deadline of one pass, as the relink worker's
MAX_PASS_S: Final = 900.0
# not a setting: what a pass keeps before its deadline beyond the flush bound
FLUSH_MARGIN_S: Final = 60.0
# not a setting: the width the status row stores (`pass_context.MAX_CURSOR`)
MAX_CURSOR: Final = 4096

_COMPACT = (",", ":")


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where the pass stands. `t0` is ClickHouse's clock in nanoseconds when the pass
    first ran: the repair judges the join versions written by then. During the walk
    (`walked` false) every namespace before (`org`, `namespace`) is done for `step`; in
    the namespace in hand, `table` and `after` (a mention, a memory id or a memory sort
    key) say where. `counts` carries the namespace's repair counts (repaired,
    not_rederived, residue) across passes. `orgs_seq` and `orgs_at` are the registry's
    `work_seq` and the time the walk or the last finished catch-up began; `catch_seq` and
    `catch_at` those of the catch-up in hand, `catch_at` empty when none is. `swept`
    counts the namespaces a step finished, `total` the namespaces the map held when the
    walk began."""

    t0: int = 0
    step: str = STEPS[0]
    org: str = ""
    namespace: str = ""
    table: str = ""
    after: tuple[str, ...] = ()
    counts: tuple[int, int, int] = (0, 0, 0)
    swept: int = 0
    total: int = 0
    walked: bool = False
    orgs_seq: int = 0
    orgs_at: str = ""
    catch_seq: int = 0
    catch_at: str = ""

    def place(self) -> tuple[object, ...]:
        """How far the pass is, to compare two cursors of one worker: a later step,
        namespace or page sorts higher during the walk, and after it a later catch-up
        or a later org of the catch-up in hand."""
        where = (STEPS.index(self.step), self.namespace, TABLES.index(self.table), self.after)
        if not self.walked:
            return (False, *where[:1], self.org, *where[1:])
        return (True, self.orgs_seq, self.orgs_at, self.org, *where)

    def may_visit(self, org: str) -> bool:
        """Whether the pass may still sweep a namespace of `org` that has no summary row:
        the walk has not ended, or a catch-up in hand has not passed `org`."""
        return not self.walked or (bool(self.catch_at) and org >= self.org)

    def fits(self) -> bool:
        """Whether the status row keeps this cursor whole."""
        return len(self._text(self.after, self.counts)) <= MAX_CURSOR

    def text(self) -> str:
        """The cursor as the status row stores it: a compact JSON array. A cursor too
        long to keep is written without `after`, so the next pass reads the table in hand
        from its start; in the residue walk, whose count restarts with it, without the
        residue count too."""
        if self.fits():
            return self._text(self.after, self.counts)
        counts = (*self.counts[:2], 0) if self.table == "memory" else self.counts
        return self._text((), counts)

    def _text(self, after: tuple[str, ...], counts: tuple[int, int, int]) -> str:
        values = [
            self.t0,
            self.step,
            self.org,
            self.namespace,
            self.table,
            list(after),
            list(counts),
            self.swept,
            self.total,
            int(self.walked),
            self.orgs_seq,
            self.orgs_at,
            self.catch_seq,
            self.catch_at,
        ]
        return json.dumps(values, ensure_ascii=False, separators=_COMPACT)

    @classmethod
    def parse(cls, text: str) -> Cursor:
        """The cursor `text` stores; the start of the pass for none, or for text this
        class did not write."""
        try:
            parts = json.loads(text) if text else []
            (t0, step, org, ns, table, after, counts, swept, total, walked, *registry) = parts
            orgs_seq, orgs_at, catch_seq, catch_at = registry
            cursor = cls(
                int(t0),
                str(step),
                str(org),
                str(ns),
                str(table),
                tuple(str(a) for a in after),
                (int(counts[0]), int(counts[1]), int(counts[2])),
                int(swept),
                int(total),
                bool(walked),
                int(orgs_seq),
                str(orgs_at),
                int(catch_seq),
                str(catch_at),
            )
        except (ValueError, TypeError, IndexError):
            return cls()
        return cursor if step in STEPS and table in TABLES else cls()


def furthest(texts: Sequence[str]) -> str:
    """Of the cursors the worker's newest passes left (`texts`), the one furthest along;
    '' for none. A pass cancelled at a lease handover writes its row when it stops, after
    the new holder wrote a later place, so the newest row alone can be behind."""
    return max(texts, key=lambda text: Cursor.parse(text).place(), default="")


def fitting(cursor: Cursor, keys: Sequence[tuple[str, ...]]) -> int:
    """How many of a page's `keys` the pass takes: through its last key whose cursor the
    status row keeps whole, so a stop there loses no count; all of them when none fits."""
    for n in range(len(keys), 0, -1):
        if replace(cursor, after=keys[n - 1]).fits():
            return n
    return len(keys)


def flush_bound(ddl_timeout_s: float, max_pass_s: float) -> float:
    """The longest one flush statement may run: the DDL statement timeout, at most half
    the pass, and half the pass when that timeout is 0 (unbounded)."""
    half = max_pass_s / 2
    return min(ddl_timeout_s, half) if ddl_timeout_s > 0 else half


@dataclass(frozen=True, slots=True)
class Summary:
    """One namespace's pass counts, stored as JSON in the `reason` of its `pass_summary`
    row. The repair writes the first three with `swept_at` null; the sweep writes the row
    whole once it has swept the namespace."""

    repaired_rows: int | None = None
    not_rederived: int | None = None
    residue_rows: int | None = None
    healed: int | None = None
    variant_groups: int | None = None
    swept_at: str | None = None

    def text(self) -> str:
        return json.dumps(asdict(self), separators=_COMPACT)

    @classmethod
    def parse(cls, text: str) -> Summary:
        """The counts `text` holds; a field it lacks, or holds in another type, is null."""
        try:
            body = json.loads(text) if text else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        kept: dict[str, Any] = {}
        for f in fields(cls):
            value = body.get(f.name)
            wanted = str if f.name == "swept_at" else int
            kept[f.name] = value if type(value) is wanted else None
        return cls(**kept)


def groups(pairs: Iterable[tuple[str, str]]) -> dict[str, frozenset[str]]:
    """Each name of the joins `pairs` to its repair group: the names the joins connect."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        root = x
        while parent.setdefault(root, root) != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    for a, b in pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    members: dict[str, set[str]] = {}
    for name in parent:
        members.setdefault(find(name), set()).add(name)
    frozen = {root: frozenset(names) for root, names in members.items()}
    return {name: frozen[find(name)] for name in parent}


def fates(
    text: str, names: Iterable[str], by_name: Mapping[str, frozenset[str]]
) -> dict[str, str | None]:
    """What becomes of each of `names` that is a group's name (`by_name`, from `groups`)
    in a stored value whose text (`claim_text`) is `text` (`endpoint_fate`), judged by
    the rule `entity.decide` counts residue by (`names_in_text`). Each group is tested
    against the text once, however many of its names the value holds."""
    named: dict[frozenset[str], frozenset[str]] = {}
    found: dict[str, str | None] = {}
    for name in names:
        group = by_name.get(name)
        if group is None:
            continue
        if group not in named:
            named[group] = names_in_text(text, group)
        found[name] = endpoint_fate(named[group], name)
    return found


def endpoint_fate(named: Collection[str], name: str) -> str | None:
    """What becomes of a stored endpoint `name` whose value's text names `named` of its
    group: `name` when the text names it (right as stored), the one other name when the
    text names exactly one and not `name` (re-derived to it), else None (not
    re-derived)."""
    if name in named:
        return name
    others = [n for n in named if n != name]
    return others[0] if len(others) == 1 else None


@dataclass
class FlattenPlan:
    """What the flatten writes for one map page: each mention's new canonical, and the
    pairs it separates (a mention and the name the gate refuses it against)."""

    rows: dict[str, str]
    separated: list[tuple[str, str]]


def flatten(facts: Facts, page: Iterable[tuple[str, str]]) -> FlattenPlan:
    """The flatten and heal of the joins (mention, canonical) of one page, each judged as
    reads judge it (`star` at `SWEEP_HOPS`): a chain becomes one hop, a cycle ends at its
    smallest name, and a join the gate refuses becomes a self row with a separated pair.
    Every write leaves every name's head where it was, so pages in any order write the
    same rows. `facts.forward` holds the rows every walk from the page follows."""
    plan = FlattenPlan({}, [])
    for mention, canonical in page:
        if mention == canonical:
            continue
        end, cycle = walk_end(facts, mention, SWEEP_HOPS)
        if cycle and _canonical(facts, end) != end:
            plan.rows[end] = end
        head = star(facts, mention, SWEEP_HOPS)
        if head == canonical:
            continue
        if head != mention:
            plan.rows[mention] = head
        elif cycle and end == mention:
            # The cycle's smallest name: the member the fold separates records the cut.
            plan.rows[mention] = mention
        else:
            partner = _partner(facts, mention, canonical)
            if partner is not None:
                plan.rows[mention] = mention
                plan.separated.append((mention, partner))
    return plan


def _canonical(facts: Facts, name: str) -> str:
    row = facts.forward.get(name)
    return row.canonical if row is not None else name


def _partner(facts: Facts, mention: str, canonical: str) -> str | None:
    """The name the gate refuses `mention` against: its row's canonical, else the head of
    that canonical, which the fold refused; None when the walk was cut by its hops and
    the row stays."""
    if identifier_mismatch(mention, canonical):
        return canonical
    head = star(facts, canonical, SWEEP_HOPS)
    return head if identifier_mismatch(mention, head) else None


def variant_head(
    heads: Sequence[str],
    weight: Mapping[str, int],
    members: Mapping[str, Sequence[str]],
    held: Collection[str],
) -> str | None:
    """The head the other `heads` of one compact form join: the largest star by summed
    degree (`weight`), the smaller name on a tie. None when the key is skipped: fewer
    than two heads, a person-held one, a pair of heads the gate refuses, or a member of a
    smaller head the gate refuses against the larger, which the join would leave alone."""
    if len(heads) < 2 or any(h in held for h in heads):
        return None
    if any(identifier_mismatch(a, b) for a, b in combinations(heads, 2)):
        return None
    largest = min(heads, key=lambda h: (-weight.get(h, 0), h))
    for head in heads:
        if head != largest and any(identifier_mismatch(m, largest) for m in members[head]):
            return None
    return largest
