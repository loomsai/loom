"""`loom knowledge vector-search status|set`: a namespace's document vector search
method over a running server's `knowledge.vector_search_status` and
`knowledge.vector_search_set` ops, as the token's principal. `set` is a dry run unless
`--apply` is passed: it prints the benchmark's recall beside its time, the estimate for
the namespace and any refusal, and changes nothing. With `--json` either command prints
the op's answer."""

from __future__ import annotations

import argparse
from typing import Any

from server.cli.knowledge_source import _call, _common
from server.knowledge.domain.vector_search_option import size

_LABELS = {"brute_force": "Brute force (full scan)", "hnsw": "HNSW index"}
_NO_REFERENCE = (
    "The benchmark has no row at this vector width. Each build checks recall on the "
    "namespace's own chunks before a search uses the index."
)


def register_knowledge_vector_search_cli(ksub: Any) -> None:
    p = ksub.add_parser(
        "vector-search",
        help="A namespace's document vector search method, over a running server.",
    )
    vsub = p.add_subparsers(dest="vector_search_command", required=True)
    p_status = vsub.add_parser(
        "status",
        help="Print the namespace's method, the state of its index, the measured "
        "trade between the two methods and each vector class's default method "
        "(knowledge.vector_search_status).",
    )
    _common(p_status, "The namespace whose documents are searched")
    p_status.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_status.set_defaults(func=_cmd_status)
    p_set = vsub.add_parser(
        "set",
        help="Set the namespace's method. Without --apply it is a dry run: it prints "
        "the trade and any refusal and changes nothing (knowledge.vector_search_set).",
    )
    _common(p_set, "The namespace whose documents are searched")
    p_set.add_argument(
        "method",
        choices=tuple(_LABELS),
        help="brute_force: compares the query with every chunk; highest recall. "
        "hnsw: candidates from a graph index, ranked exactly; approximate, faster on a "
        "large namespace, stores the vectors a second time",
    )
    p_set.add_argument("--apply", action="store_true", help="Set the method")
    p_set.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_set.set_defaults(func=_cmd_set)


def reference_line(out: dict[str, Any]) -> str:
    """The benchmark's recall beside its time, for both methods."""
    row = out.get("reference")
    if not row:
        return _NO_REFERENCE
    return (
        f"Benchmark at {row['chunks']:,} chunks of {row['dims']:,} dimensions (synthetic "
        f"vectors): brute force found {round(row['recall_brute_force'] * 1000):,} of every "
        f"1,000 true top-ten results in {row['p95_brute_force_ms']:,.0f} ms; the HNSW index "
        f"found {round(row['recall_hnsw'] * 1000):,} in {row['p95_hnsw_ms']:,.0f} ms "
        "(p95, default search)."
    )


def _trade(out: dict[str, Any]) -> list[str]:
    """The reference line, the estimate for this namespace and whether `hnsw` may be set."""
    cost = out["estimate"]
    minutes = max(1, round(cost["build_seconds"] / 60))
    return [
        reference_line(out),
        f"An HNSW index of this namespace's {out['chunks_live']:,} chunks: about "
        f"{size(cost['storage_bytes'])} more storage, {size(cost['memory_bytes'])} of "
        f"ClickHouse vector index memory, about {minutes:,} min to build.",
        "hnsw may be set." if out["eligible"] else f"hnsw may not be set: {out['refusal']}",
    ]


def _class_defaults(out: dict[str, Any]) -> list[str]:
    """The default method of each vector class, with the tables a `codes_first` default
    reads exactly; no line from a server that does not report them."""
    parts = [
        f"{d['vector_class']} {d['method']}"
        + (f" (exact: {', '.join(d['exact_tables'])})" if d["exact_tables"] else "")
        for d in out.get("class_defaults") or []
    ]
    return ["Class defaults: " + "; ".join(parts)] if parts else []


# How the server counted the loaded bytes; a server one release behind says nothing.
_COUNTED_BY = {"observed": " (observed)", "block_capacity": " (block model)"}


def _show_status(out: dict[str, Any]) -> None:
    lines = [f"Method: {out['method']} ({_LABELS.get(out['method'], out['method'])})"]
    state = f"State: {out['state']}"
    limit = out.get("budget_limit") or ""
    if out["serving"]:
        state += ", serving searches that set only their query"
    elif out["reason"] == "held" and limit:
        state += f", held by {limit}: {out['detail']}"
    elif out["reason"] == "queued" and limit:
        state += f", queued ({limit}): {out['detail']}"
    elif out["reason"]:
        state += f" ({out['reason']}): {out['detail']}"
    lines.append(state)
    if out["method"] == "hnsw":
        lines.append(
            f"Index: {out['embedding_model']}, {out['embedding_dim']:,} dimensions; "
            f"{out['chunks_indexed']:,} of {out['chunks_live']:,} chunks indexed in "
            f"{out['parts']:,} parts, {out['dead_share']:.1%} dead rows; "
            f"{size(out['index_bytes'])} on disk, {size(out['memory_bytes'])} loaded"
            f"{_COUNTED_BY.get(out.get('memory_counted_by') or '', '')}."
        )
        if out["checked_recall"] is not None:
            lines.append(
                f"Checked recall@10 on this namespace's own chunks: {out['checked_recall']:.3f} "
                f"(built {out['built_at'] or 'never'}, verified {out['verified_at'] or 'never'})."
            )
    print("\n".join(lines + _trade(out) + _class_defaults(out)))


def _show_set(out: dict[str, Any]) -> None:
    changed = "set" if out["changed"] else "unchanged"
    print(f"Method: {out['method']} ({changed}); state: {out['state']}.")
    print("\n".join(_trade(out)))


def _show_dry_run(out: dict[str, Any]) -> None:
    print(f"Dry run: nothing changed. The method is {out['method']}; pass --apply to set it.")
    print("\n".join(_trade(out)))


def _cmd_status(args: argparse.Namespace) -> int:
    # With no `show`, `_call` prints the op's answer as JSON.
    show = None if args.json else _show_status
    return _call(args, "knowledge.vector_search_status", {}, show=show)


def _cmd_set(args: argparse.Namespace) -> int:
    # Only `--apply` sends the write. `--json` changes what is printed: with no `show`,
    # `_call` prints the op's answer as JSON.
    body = {"method": args.method, "dry_run": not args.apply}
    show = _show_set if args.apply else _show_dry_run
    return _call(args, "knowledge.vector_search_set", body, show=None if args.json else show)
