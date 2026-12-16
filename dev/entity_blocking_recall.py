#!/usr/bin/env python3
"""Blocking recall of the alias map's resolver, measured on a stored map.

Reads every live join of `loom.entity_canonical_map` (read only), files every name of
each namespace under its blocking keys in memory, and checks, for each join the
identifier gate allows, whether the resolver would read its canonical as a candidate if
the mention were new: the canonical itself shares a key with the mention (direct), or
another name of its star does (via the star), under the per-key and range caps the
resolver reads with. Reports recall by strategy and by namespace size, the misses by
edit distance, and, for namespaces over 5,000 names, the share of each join's canonical
a read of 5,000 arbitrary names would hold, the baseline a capped namespace scan gives.

Prints counts only, never a name.

Usage:
    python dev/entity_blocking_recall.py [--org X] [--json]
"""

# ruff: noqa: E402  — server.* imports need repo root on the path first

from __future__ import annotations

import argparse
import bisect
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dev._ch_target import TargetError, add_target_args, resolve_target
from server.memory.domain.entity_blocking import (
    WINDOW_KINDS,
    name_keys,
    prefix_range,
    query_keys,
)
from server.memory.domain.graph_quality import identifier_mismatch
from server.memory.store.entity_identity import PER_KEY, RANGE_CAP

# The baseline: a namespace scan capped at this many arbitrary names.
CAPPED_READ = 5000
SIZES = ((1_000, "<1k"), (5_000, "1k-5k"), (50_000, "5k-50k"))


class Index:
    """One namespace's names filed under their keys, as `loom.entity_name_keys` holds
    them, answering the resolver's two candidate reads with their caps."""

    def __init__(self, names: set[str]) -> None:
        self.by_key: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        for name in names:
            for k in name_keys(name):
                self.by_key[(k.kind, k.key)].append((k.clen, name))
        for rows in self.by_key.values():
            rows.sort()
        self.files = sorted(key for kind, key in self.by_key if kind == "i")

    def candidates(self, mention: str) -> tuple[set[str], bool]:
        """The stored names the new name `mention` reads, itself left out, and whether a
        cap cut a read."""
        found: set[str] = set()
        cut = False
        for q in query_keys(mention):
            rows = [(c, n) for c, n in self.by_key.get((q.kind, q.key), ()) if n != mention]
            if q.kind in WINDOW_KINDS:
                groups = [[n for c, n in rows if c == clen] for clen in range(q.lo, q.hi + 1)]
            else:
                groups = [[n for c, n in rows if q.lo <= c <= q.hi]]
            for group in groups:
                cut |= len(group) > PER_KEY
                found.update(group[:PER_KEY])
        if prefix := prefix_range(mention):
            longer = self._range(prefix, mention)
            cut |= len(longer) > RANGE_CAP
            found.update(longer[:RANGE_CAP])
        return found, cut

    def _range(self, prefix: str, mention: str) -> list[str]:
        """The names under the `i` keys that continue `prefix` with no `/` after it."""
        out: list[str] = []
        at = bisect.bisect_left(self.files, prefix)
        while at < len(self.files) and self.files[at].startswith(prefix):
            rest = self.files[at][len(prefix) :]
            if rest and "/" not in rest:
                out += [n for _c, n in self.by_key[("i", self.files[at])] if n != mention]
            at += 1
        return out


def edit_distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1]


def size_bucket(n: int) -> str:
    return next((label for bound, label in SIZES if n < bound), ">=50k")


def measure(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_ns: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_ns[(r["org"], r["namespace"])].append(r)
    total: Counter[str] = Counter()
    strategy: dict[str, Counter[str]] = defaultdict(Counter)
    size: dict[str, Counter[str]] = defaultdict(Counter)
    missed_by_distance: Counter[str] = Counter()
    capped: list[float] = []
    for ns_rows in by_ns.values():
        heads = {r["mention_text"]: r["canonical_text"] for r in ns_rows}
        names = set(heads) | set(heads.values())
        index = Index(names)
        bucket = size_bucket(len(names))
        for r in ns_rows:
            mention, canonical = r["mention_text"], r["canonical_text"]
            if mention == canonical or identifier_mismatch(mention, canonical):
                continue
            found, cut = index.candidates(mention)
            direct = canonical in found
            via_star = direct or any(heads.get(c, c) == canonical for c in found)
            outcome = "direct" if direct else "via_star" if via_star else "missed"
            for counter in (total, strategy[r["strategy"] or "-"], size[bucket]):
                counter[outcome] += 1
                counter["cut"] += cut
            if outcome == "missed":
                distance = edit_distance(mention, canonical)
                missed_by_distance[str(distance) if distance < 3 else "3+"] += 1
            if len(names) > CAPPED_READ:
                capped.append(CAPPED_READ / len(names))
    return {
        "joins": sum(total[k] for k in ("direct", "via_star", "missed")),
        "recall": _recall(total),
        "by_strategy": {k: {**v, "recall": _recall(v)} for k, v in sorted(strategy.items())},
        "by_namespace_size": {k: {**v, "recall": _recall(v)} for k, v in sorted(size.items())},
        "missed_by_edit_distance": dict(sorted(missed_by_distance.items())),
        "capped_read_recall_over_5000_names": (sum(capped) / len(capped)) if capped else None,
    }


def _recall(c: Counter[str]) -> float | None:
    n = c["direct"] + c["via_star"] + c["missed"]
    return (c["direct"] + c["via_star"]) / n if n else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_target_args(parser)
    parser.add_argument("--org", default=None, help="Only this org's namespaces")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    try:
        client = resolve_target(args).client()
    except TargetError as e:
        print(f"entity_blocking_recall: {e}", file=sys.stderr)
        return 2
    result = client.query(
        """
        SELECT toString(org) AS org, toString(namespace) AS namespace, mention_text,
               canonical_text, toString(strategy) AS strategy
        FROM loom.entity_canonical_map FINAL
        WHERE tombstoned_at IS NULL AND (org = {org:String} OR {org:String} = '')
        """,
        parameters={"org": args.org or ""},
    )
    report = measure(list(result.named_results()))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for key, value in report.items():
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
