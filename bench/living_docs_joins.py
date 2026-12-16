"""The ledger metrics of living documents, over an export of `loom.agent_events`. Each is
read per session, `(org, session_id)`; rows with no session are left out.

    hook_tokens   hook document tokens per session: the largest `session_document_tokens`
                  argument of its memory.for_file rows. Guardrail: p50 at most 600, p95 at
                  most 2,000.
    covering      sessions in anchored repositories that receive a covering section:
                  sessions with a memory.for_file row with `out_documents_shown` above 0,
                  over sessions with a memory.for_file row tagged `repo:<id>` of a repository
                  the anchors export names. Target: at least 50 %.
    handed_used   each section's first offer in a session (`out_document_sections` of
                  memory.for_file) followed in the session by a knowledge.get,
                  knowledge.outline, knowledge.upsert or knowledge.update_metadata of its
                  document. Target: at least 20 %.
    stale_action  sessions where a hit an open mark ranked lower (`out_marked_sections` of
                  knowledge.search and loom_search) is followed by a code read of a path its
                  section anchors (a code.* or memory.for_file row whose `path` is one; a
                  glob anchor covers the paths under its literal prefix, a document-level
                  anchor every section), a knowledge.upsert of the document or a
                  knowledge.update_metadata of it. Target: at least 30 %. Each entry's own
                  share is printed beside it.

Both section lists are JSON arrays of `namespace|source_uri#section_key`, the URI cut at
URI_CHARS, so documents are matched on that much of their URI. The ledger records no
`confirm` argument, so any knowledge.update_metadata of the document counts as its confirm.

Inputs, as bench/living_docs/README.md exports them: --ledger (JSONL rows `{ts, org,
namespace, session_id, operation, args}`) and --anchors (JSONL rows `{namespace,
source_uri, section_key, path, kind, repo_id}` of the live anchors). No provider is called:

    export PYTHONPATH=$PWD
    .venv/bin/python bench/living_docs_joins.py --ledger ledger.jsonl --anchors anchors.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.living_docs_label import Rate, percentile, read_jsonl  # noqa: E402

TOKENS_P50_MAX = 600
TOKENS_P95_MAX = 2_000
COVERING_MIN = 0.50
HANDED_USED_MIN = 0.20
STALE_ACTION_MIN = 0.30
FOR_FILE = "memory.for_file"
DOCUMENT_USES = frozenset(
    {"knowledge.get", "knowledge.outline", "knowledge.upsert", "knowledge.update_metadata"}
)
DOCUMENT_WRITES = frozenset({"knowledge.upsert", "knowledge.update_metadata"})
SEARCHES = frozenset({"knowledge.search", "loom_search"})
URI_CHARS = 160  # the ledger cuts a longer source URI in a section entry

Row = Mapping[str, Any]
Entry = tuple[str, str, str]  # namespace, source_uri, section_key


def sessions(rows: Iterable[Row]) -> dict[tuple[str, str], list[Row]]:
    """(org, session_id) -> its rows in time order."""
    out: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in rows:
        if r.get("session_id") not in (None, "", "-"):
            out[(r["org"], r["session_id"])].append(r)
    for held in out.values():
        held.sort(key=lambda r: str(r["ts"]))
    return dict(out)


def number(row: Row, key: str) -> int:
    try:
        return int(row["args"].get(key, 0))
    except (TypeError, ValueError):
        return 0


def entries(row: Row, key: str) -> list[Entry]:
    """The `namespace|source_uri#section_key` entries of a JSON array argument; none when
    the row has no such argument or it is not one."""
    try:
        listed = json.loads(row["args"].get(key) or "[]")
    except ValueError:
        return []
    out = []
    for text in listed if isinstance(listed, list) else []:
        ns, bar, rest = str(text).partition("|")
        uri, hash_, section = rest.rpartition("#")
        if bar and hash_:
            out.append((ns, uri, section))
    return out


def document(row: Row) -> tuple[str, str]:
    return (row["namespace"], str(row["args"].get("source_uri", ""))[:URI_CHARS])


def first_seen(rows: Sequence[Row], key: str, operations: frozenset[str]) -> dict[Entry, int]:
    """Each entry of `key` on a row of `operations`, with the index of its first row."""
    seen: dict[Entry, int] = {}
    for i, r in enumerate(rows):
        if r["operation"] in operations:
            for e in entries(r, key):
                seen.setdefault(e, i)
    return seen


def hook_tokens(by_session: Mapping[Any, Sequence[Row]]) -> dict[str, Any]:
    tokens = [
        max(number(r, "session_document_tokens") for r in held)
        for rows in by_session.values()
        if (held := [r for r in rows if "session_document_tokens" in r["args"]])
    ]
    p50, p95 = percentile(tokens, 0.5), percentile(tokens, 0.95)
    return {
        "sessions": len(tokens),
        "p50": p50,
        "p95": p95,
        "passes": bool(tokens) and p50 <= TOKENS_P50_MAX and p95 <= TOKENS_P95_MAX,
    }


def tagged(row: Row, repo_ids: frozenset[str]) -> bool:
    tags = str(row["args"].get("tags", "")).split(",")
    return any(t.startswith("repo:") and t.removeprefix("repo:") in repo_ids for t in tags)


def covering(by_session: Mapping[Any, Sequence[Row]], repo_ids: frozenset[str]) -> Rate:
    anchored = [
        rows
        for rows in by_session.values()
        if any(r["operation"] == FOR_FILE and tagged(r, repo_ids) for r in rows)
    ]
    shown = sum(
        1
        for rows in anchored
        if any(r["operation"] == FOR_FILE and number(r, "out_documents_shown") > 0 for r in rows)
    )
    return Rate(shown, len(anchored))


def handed_used(by_session: Mapping[Any, Sequence[Row]]) -> Rate:
    used = offered = 0
    for rows in by_session.values():
        for (ns, uri, _), i in first_seen(
            rows, "out_document_sections", frozenset({FOR_FILE})
        ).items():
            offered += 1
            used += any(
                r["operation"] in DOCUMENT_USES and document(r) == (ns, uri) for r in rows[i + 1 :]
            )
    return Rate(used, offered)


def anchor_paths(anchors: Iterable[Row]) -> dict[Entry, list[Row]]:
    out: dict[Entry, list[Row]] = defaultdict(list)
    for a in anchors:
        if a["path"]:
            out[(a["namespace"], a["source_uri"][:URI_CHARS], a["section_key"])].append(a)
    return dict(out)


def reads_anchored(row: Row, anchors: Sequence[Row]) -> bool:
    """A code read of a path one of `anchors` names (a glob's, any path under its prefix)."""
    path = str(row["args"].get("path", ""))
    if not path or not (row["operation"] == FOR_FILE or row["operation"].startswith("code.")):
        return False
    return any(
        path.startswith(a["path"]) if a["kind"] == "glob" else path == a["path"] for a in anchors
    )


def acts_on(row: Row, entry: Entry, paths: Mapping[Entry, list[Row]]) -> bool:
    ns, uri, _ = entry
    if row["operation"] in DOCUMENT_WRITES:
        return document(row) == (ns, uri)
    return reads_anchored(row, [*paths.get(entry, []), *paths.get((ns, uri, ""), [])])


def stale_action(
    by_session: Mapping[Any, Sequence[Row]], paths: Mapping[Entry, list[Row]]
) -> dict[str, Rate]:
    """Per session and per entry: a stale hit followed in the session by an act on it."""
    acted: dict[Any, list[bool]] = {}
    for key, rows in by_session.items():
        seen = first_seen(rows, "out_marked_sections", SEARCHES)
        if seen:
            acted[key] = [any(acts_on(r, e, paths) for r in rows[i + 1 :]) for e, i in seen.items()]
    every = [a for held in acted.values() for a in held]
    return {
        "sessions": Rate(sum(1 for held in acted.values() if any(held)), len(acted)),
        "entries": Rate(sum(every), len(every)),
    }


def joins(ledger: Iterable[Row], anchors: Sequence[Row]) -> dict[str, Any]:
    by_session = sessions(ledger)
    repo_ids = frozenset(str(a["repo_id"]) for a in anchors if a.get("repo_id"))
    shown = covering(by_session, repo_ids)
    used = handed_used(by_session)
    stale = stale_action(by_session, anchor_paths(anchors))
    return {
        "hook_tokens": hook_tokens(by_session),
        "covering": shown.as_dict() | {"passes": (shown.point or 0.0) >= COVERING_MIN},
        "handed_used": used.as_dict() | {"passes": (used.point or 0.0) >= HANDED_USED_MIN},
        "stale_action": stale["sessions"].as_dict()
        | {
            "entries": stale["entries"].as_dict(),
            "passes": (stale["sessions"].point or 0.0) >= STALE_ACTION_MIN,
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--ledger", type=Path, required=True)
    ap.add_argument("--anchors", type=Path, required=True)
    args = ap.parse_args(argv)
    print(json.dumps(joins(read_jsonl(args.ledger), read_jsonl(args.anchors)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
