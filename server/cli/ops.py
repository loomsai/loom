"""Operator command bodies for the `loom` CLI: recalibration, knowledge rechunk
and lexical stats, the state and the reset of a namespace's postings, and the
sensitivity and integrity repairs. `loom --help` lists them."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli._ch import OrgFree, dry_run_orgs, reads, run_connected, writes


def _cmd_recalibrate(args: argparse.Namespace) -> int:
    """Manually trigger the recalibration worker pass.

    Same logic as the weekly recalibration worker, but immediate. Use after
    shipping a new corpus so per-NS thresholds activate without waiting up to
    a week. Exit 0 on success, 1 on probe failure.
    """
    import sys

    from server.memory.workers.recalibration import run_pass

    async def _run(ch: Any) -> int:
        try:
            result = await run_pass()
        except Exception as e:  # noqa: BLE001 — a failed probe is exit 1, the calibration stays
            print(f"recalibration failed: probe error: {e}", file=sys.stderr)
            return 1
        if not result.ran:
            # Skipped on a fake embedder is OK, not a failure.
            print(f"recalibration skipped: {result.skipped_reason}", file=sys.stderr)
            return 0
        assert result.new_calibration_at is not None  # set whenever the pass ran
        print(f"✓ recalibration complete at {result.new_calibration_at.isoformat()}")
        if result.drift_warnings:
            print(f"  {len(result.drift_warnings)} drift warning(s):")
            for w in result.drift_warnings:
                print(f"    - {w}")
        return 0

    return run_connected(_run, org_free=writes("the embedder's calibration, deployment-wide"))


# ----------------------------------------------------------------------
# loom rechunk — re-ingest stored documents through the current chunker
# ----------------------------------------------------------------------


async def rechunk_namespace(
    org: str,
    namespace: str,
    *,
    source_uri: str = "",
    dry_run: bool = False,
    page_size: int = 100,
) -> dict[str, Any]:
    """Re-run every live document in a namespace through knowledge.upsert
    from its stored content: the current chunker
    (sections + breadcrumb) and embedder replace the chunks, old chunks are
    superseded, and the term-frequency views see the new rows. Blobs are
    carried forward by upsert. Returns counts; `dry_run` only lists."""
    # not served: re-chunks the stored text, whose hidden marks the same text keeps
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.knowledge.store import documents as documents_repo

    docs: list[Mapping[str, Any]] = []
    cursor: tuple[Any, str, str] | None = None
    while True:
        page = await documents_repo.list_with_chunk_counts(
            org,
            [namespace],
            include_superseded=False,
            # One source reads its own prefix of the namespace, not the whole of it.
            uri_prefixes=[source_uri] if source_uri else None,
            cursor=cursor,
            limit=page_size,
        )
        if not page:
            break
        docs.extend(page)
        last = page[-1]
        cursor = (last["ingested_at"], namespace, last["source_uri"])
        if len(page) < page_size:
            break
    if source_uri:
        docs = [d for d in docs if d.get("source_uri") == source_uri]

    out: dict[str, Any] = {
        "namespace": namespace,
        "documents": len(docs),
        "rechunked": 0,
        "chunks_before": 0,
        "chunks_after": 0,
        "failed": [],
        "dry_run": dry_run,
    }
    for d in docs:
        uri = str(d["source_uri"])
        out["chunks_before"] += int(d.get("chunk_count") or d.get("chunks") or 0)
        if dry_run:
            continue
        row = await documents_repo.get_one(org, namespace, uri)
        if row is None:
            out["failed"].append(f"{uri}: no live document row")
            continue
        try:
            meta = json.loads(row.metadata) if row.metadata else {}
        except (TypeError, ValueError):
            meta = {}
        try:
            res = await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=org,
                    namespace=namespace,
                    source_uri=uri,
                    content=row.content,
                    title=row.title or "",
                    description=row.description or "",
                    tags=list(row.tags or []),
                    metadata=meta if isinstance(meta, dict) else {},
                ),
                # A write of the source since the read refuses this one.
                read_version=row.version,
                review_route="internal:rechunk",
            )
        except PublicationPending:
            # Committed: the delivery worker publishes the row, and the answer carries
            # no chunk count, so `chunks_after` leaves this document out.
            out["rechunked"] += 1
            continue
        except Exception as e:  # noqa: BLE001 — one bad document must not stop the pass
            out["failed"].append(f"{uri}: {type(e).__name__}: {e}")
            continue
        out["rechunked"] += 1
        out["chunks_after"] += int(res.chunks_created)
    return out


def _cmd_rechunk(args: argparse.Namespace) -> int:
    """Re-chunk and re-embed a namespace's documents from stored content so
    documents ingested by an older build get section metadata, chunk context and
    document frequency. Idempotent; costs one embedding call per new chunk."""

    async def _run(ch: Any) -> int:
        out = await rechunk_namespace(
            args.org,
            args.namespace,
            source_uri=args.source_uri or "",
            dry_run=bool(args.dry_run),
        )
        verb = "would re-chunk" if out["dry_run"] else "re-chunked"
        print(
            f"{verb} {out['rechunked'] if not out['dry_run'] else out['documents']} of "
            f"{out['documents']} document(s) in {args.org}/{args.namespace}: "
            f"{out['chunks_before']} chunk(s) before"
            + ("" if out["dry_run"] else f", {out['chunks_after']} after")
        )
        for f in out["failed"]:
            print(f"  failed: {f}")
        return 1 if out["failed"] else 0

    return run_connected(_run, orgs=dry_run_orgs(args))


# ----------------------------------------------------------------------
# loom lexical-stats-rebuild — recompute BM25 document frequency and spelling counts
# ----------------------------------------------------------------------


def _cmd_lexical_stats_rebuild(args: argparse.Namespace) -> int:
    """Recompute BM25 document frequency for a namespace from its live rows
    (knowledge chunks, memory excerpts, session turns), and the spelling counts of its
    memory excerpts. Run after bulk deletes / supersessions or on a schedule; the views
    only see inserts. `--backfill` fills the session statistics of every namespace
    instead."""

    from server.memory.store import term_freq as term_freq_repo

    if args.backfill:
        if args.org or args.namespace:
            print(
                "error: --backfill fills every namespace: drop --org and --namespace",
                file=sys.stderr,
            )
            return 2

        async def _backfill(ch: Any) -> int:
            n = await term_freq_repo.backfill_sessions(ch)
            print(f"session statistics filled for {n} namespace(s)")
            return 0

        return run_connected(
            _backfill, org_free=writes("session statistics of every org's namespaces")
        )
    if not (args.org and args.namespace):
        print(
            "error: name the namespace with --org and --namespace, or pass --backfill",
            file=sys.stderr,
        )
        return 2
    # The spelling counts are of memory excerpts: --no-memory skips them too.
    planes = tuple(
        p for p in term_freq_repo.PLANES if getattr(args, "memory" if p == "spelling" else p, True)
    )

    async def _run(ch: Any) -> int:
        # not served: term counts only
        deleted = await term_freq_repo.rebuild(
            ch, org=args.org, namespace=args.namespace, planes=planes
        )
        for plane, n in deleted.items():
            print(f"{plane}: replaced {n} aggregate row(s) for {args.org}/{args.namespace}")
        return 0

    return run_connected(_run, orgs=(args.org,))


# ----------------------------------------------------------------------
# loom lexical-postings-status / lexical-postings-reset — a namespace's postings
# ----------------------------------------------------------------------


def _at(when: Any) -> str:
    """A time ClickHouse answered, in UTC to the second."""
    return f"{when:%Y-%m-%dT%H:%M:%SZ}"


def _postings_line(org: str, row: Mapping[str, Any]) -> str:
    """One namespace's postings as `loom lexical-postings-status` prints them."""
    line = (
        f"{org}/{row['namespace']}  {row['state']}  "
        f"{int(row['chunk_rows'])} of {int(row['rankable_chunks'])} chunk(s) with postings  "
    )
    if row["checked_at"]:
        line += (
            f"last check {_at(row['checked_at'])}: filled {int(row['filled_by_last_check'])}, "
            f"found {int(row['orphans_found_by_last_check'])} version(s) without chunks"
        )
    else:
        line += "no finished check on record"
    if row["reset_requested_at"]:
        line += f"  reset requested {_at(row['reset_requested_at'])}"
    return line


def _cmd_lexical_postings_status(args: argparse.Namespace) -> int:
    """Print the state of the postings of each namespace of an org, or of one: its
    state, its chunk rows against the chunks lexical search ranks (the two counts a
    search compares before it ranks a complete namespace from its postings), the last
    check and a reset still to be answered; the largest first. It writes nothing."""
    from server.embedding import get_embedder
    from server.knowledge.store import chunk_terms

    async def _run(ch: Any) -> int:
        rows = await chunk_terms.postings(
            args.org, args.namespace or None, model=get_embedder().model_name, ch=ch
        )
        for row in rows:
            print(_postings_line(args.org, row))
        if not rows:
            scope = f"{args.org}/{args.namespace}" if args.namespace else args.org
            print(f"{scope} holds no document chunk and no postings")
        return 0

    return run_connected(_run, org_free=reads("reads the state of an org's postings"))


def _cmd_lexical_postings_reset(args: argparse.Namespace) -> int:
    """Ask the postings worker to delete one namespace's postings and write them again
    from its chunks. The command writes the request and deletes nothing: the worker
    marks the namespace `filling`, deletes the postings `RESET_HOLD_SECONDS` later and
    fills them. From that mark until the worker's clean check, searches of the namespace
    rank from chunk text: the same results, at the cost of reading its text. The parser
    requires `--namespace`, and the command refuses a namespace that holds no chunk and
    no postings, which the request would otherwise leave a row for."""
    from server.embedding import get_embedder
    from server.knowledge.domain.chunk_terms import RESET_HOLD_SECONDS
    from server.knowledge.store import chunk_terms
    from server.memory.domain.provenance import cli_actor

    scope = f"{args.org}/{args.namespace}"

    async def _run(ch: Any) -> int:
        held = await chunk_terms.postings(
            args.org, args.namespace, model=get_embedder().model_name, ch=ch
        )
        if not held:
            print(
                f"error: {scope} holds no document chunk and no postings: nothing to reset",
                file=sys.stderr,
            )
            return 1
        await chunk_terms.request_terms_reset(
            args.org, args.namespace, actor=cli_actor(args.cmd), ch=ch
        )
        print(
            f"reset requested for the postings of {scope}; nothing is deleted yet.\n"
            "The postings worker marks the namespace filling at its next pass, deletes "
            f"its postings {RESET_HOLD_SECONDS} s later and writes them again from the "
            "namespace's chunks. No chunk is touched.\n"
            "Search of the namespace answers throughout with the same results: from "
            "that pass on its lexical leg ranks from chunk text, which costs more a "
            "search, until the worker has refilled the namespace and found it complete.\n"
            f"Follow it with: loom lexical-postings-status --org {args.org} "
            f"--namespace {args.namespace}"
        )
        return 0

    return run_connected(_run, orgs=(args.org,))


def _add_lexical_postings_parsers(sub: Any) -> None:
    """`loom lexical-postings-status` and `loom lexical-postings-reset`."""
    p_status = sub.add_parser(
        "lexical-postings-status",
        help="Print the state of the postings (each chunk's stored term counts) of every "
        "namespace of an org, the largest first: none, filling or complete, the chunks "
        "with postings, the last check and a reset still to be answered. Read-only.",
    )
    p_status.add_argument("--org", required=True, help="Org whose namespaces are listed")
    p_status.add_argument("--namespace", default="", help="Only this namespace")
    p_status.set_defaults(func=_cmd_lexical_postings_status)

    p_reset = sub.add_parser(
        "lexical-postings-reset",
        help="Ask the postings worker to delete one namespace's postings and write them "
        "again from its chunks, after a suspected fault. The command deletes nothing "
        "itself and touches no chunk. Search answers throughout with the same results: "
        "searches of the namespace rank from chunk text, at a higher cost, until the "
        "worker has refilled it. "
        "It does not rebuild document frequencies: that is lexical-stats-rebuild.",
    )
    p_reset.add_argument("--org", required=True, help="Org that owns the namespace")
    p_reset.add_argument(
        "--namespace", required=True, help="Namespace whose postings are written again"
    )
    p_reset.set_defaults(func=_cmd_lexical_postings_reset)


# ---------------------------------------------------------------------------
# loom sensitivity-sweep / loom integrity-repair
# ---------------------------------------------------------------------------


def _cmd_sensitivity_sweep(args: argparse.Namespace) -> int:
    """Label live rows the sensitivity detector would have labelled on write.

    `--dry-run` (default) prints the counts by level, by probe shape and by
    namespace and writes nothing. `--apply` writes one new memory version per
    labelled row, tombstones a `high` row's embedding rows and entity
    vectors, tags a `medium` row's embedding rows. The closing line is the
    high-sensitivity invariant: live `high` rows that still have a live embedding row.
    """
    return run_connected(
        lambda ch: _sensitivity_sweep_run(ch, args),
        org_free=_sweep_org_free(args),
    )


async def _sensitivity_sweep_run(ch: Any, args: argparse.Namespace) -> int:
    from server.memory.app import sensitivity_sweep as sweep
    from server.settings import settings

    org = args.org or None
    ns = args.namespace or None
    limit = args.limit
    report = await sweep.scan(
        org=org,
        namespace=ns,
        since_days=int(args.since_days or 0) or None,
        limit=limit,
        # A small `--limit` still reads the scope in pages as large as the worker's.
        page_size=max(limit, int(settings.sensitivity_sweep_max_rows_per_pass)),
        pages=None,  # page through the whole scope, up to `--limit` candidates
        only_shapes=getattr(args, "only_shape", None) or None,
        ch=ch,
    )
    levels, shapes = report.by_level, report.by_shape
    scope = " ".join(x for x in (f"org={org}" if org else "", f"namespace={ns}" if ns else "") if x)
    print(
        f"{report.scanned} unlabelled row(s) matched the coarse shape filter"
        + (f" ({scope})" if scope else "")
        + ("; --limit candidates found — re-run after applying" if report.truncated else "")
    )
    print(
        f"detector would label {len(report.candidates)}: high={levels.get('high', 0)} "
        f"medium={levels.get('medium', 0)} | shapes: credential={shapes.get('credential', 0)} "
        f"email={shapes.get('email', 0)} phone={shapes.get('phone', 0)} "
        f"other={shapes.get('other', 0)}"
    )
    per_ns = sorted(report.by_namespace().items(), key=lambda kv: -sum(kv[1].values()))
    for (o, n), c in per_ns[: int(args.show)]:
        print(f"  {o}/{n:<40} high={c.get('high', 0):>4} medium={c.get('medium', 0):>5}")
    if len(per_ns) > int(args.show):
        print(f"  … {len(per_ns) - int(args.show)} more namespace(s)")
    rc = 0
    if not args.dry_run and report.candidates:
        result = await sweep.apply(report.candidates, ch=ch)
        print(f"applied: {json.dumps(result.as_dict(), sort_keys=True)}")
        for err in result.errors[:10]:
            print(f"  error: {err}", file=sys.stderr)
        if result.errors:
            rc = 1
    elif report.candidates:
        print("dry run — pass --apply to write the labels")
        rc = 1
    high_live = await sweep.high_with_embedding_count(org=org, namespace=ns, ch=ch)
    print(f"invariant: high rows with a live embedding row = {high_live}")
    return rc if high_live == 0 else 1


def _cmd_integrity_repair(args: argparse.Namespace) -> int:
    """Read the three row-level invariants and, with
    `--apply`, re-emit the dim-0-with-vector rows with their true dimension.
    The drift and valid_to counts are listed, not repaired."""
    return run_connected(
        lambda ch: _integrity_repair_run(ch, args),
        org_free=_repair_org_free(args),
    )


async def _integrity_repair_run(ch: Any, args: argparse.Namespace) -> int:
    from server.memory.store import integrity as repo

    org = args.org or None
    ns = args.namespace or None
    counts = await repo.integrity_counts(ch=ch)
    print(
        "gauges: " + " ".join(f"{k}={counts.get(k, 0)}" for k in repo.GAUGES) + " (deployment-wide)"
    )
    rows = await repo.dim0_with_vector_rows(limit=int(args.limit), org=org, namespace=ns, ch=ch)
    by_ns: dict[str, int] = {}
    for r in rows:
        key = f"{r.get('org')}/{r.get('namespace')}"
        by_ns[key] = by_ns.get(key, 0) + 1
    print(f"{len(rows)} dim-0 row(s) holding a vector in scope")
    for key, n in sorted(by_ns.items(), key=lambda kv: -kv[1])[: int(args.show)]:
        print(f"  {key:<50} rows={n:>5}")
    drift = await repo.drift_sample(limit=int(args.show), org=org, namespace=ns, ch=ch)
    if drift:
        print("tombstone/status drift, largest first (listed, not repaired):")
        for d in drift:
            print(
                f"  {d['org']}/{str(d['namespace']):<40} status={d['status']:<11} "
                f"rows={int(d['n']):>6}"
            )
    rc = 0
    if rows and not args.dry_run:
        n = await repo.repair_dim0_rows(rows, ch=ch)
        print(f"re-emitted {n} embedding row(s) with embedding_dim = length(embedding)")
        counts = await repo.integrity_counts(ch=ch)
        print("gauges after: " + " ".join(f"{k}={counts.get(k, 0)}" for k in repo.GAUGES))
    elif rows:
        print("dry run — pass --apply to re-emit them")
        rc = 1
    return rc if not any(counts.get(k, 0) for k in repo.GAUGES) else max(rc, 1)


def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive integer") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive integer")
    return n


def _add_sensitivity_sweep_parser(sub: Any) -> None:
    """`loom sensitivity-sweep`: the detector's late pass."""
    p_ssw = sub.add_parser(
        "sensitivity-sweep",
        help="Label live rows the sensitivity detector would have "
        "labelled on write but a path skipped. Dry run by default: "
        "counts by level, probe shape and namespace. --apply writes one new version "
        "per row, tombstones a high row's embedding rows and tags a medium row's. "
        "The closing line is the high-sensitivity invariant (high rows with a live "
        "embedding).",
    )
    p_ssw.add_argument("--org", default="", help="Limit to one org")
    p_ssw.add_argument("--namespace", default="", help="Limit to one namespace")
    p_ssw.add_argument(
        "--since-days", type=int, default=0, help="Only rows created in the last N days (0 = all)"
    )
    p_ssw.add_argument(
        "--limit",
        type=_positive_int,
        default=20000,
        help="Candidates found per run, labelled with --apply (default 20000)",
    )
    p_ssw.add_argument("--show", type=int, default=20, help="Namespaces to print")
    p_ssw.add_argument(
        "--only-shape",
        action="append",
        choices=["credential", "email", "phone", "other"],
        help="Select only rows of this probe shape (repeatable); credential is every row "
        "the detector reads as high (a credential, card number, SSN or stated PIN); the "
        "phone shape is a ten-digit run and the noisiest, so apply credential + email first",
    )
    add_apply_flags(p_ssw, writes="write the labels")
    p_ssw.set_defaults(func=_cmd_sensitivity_sweep)


def _add_recalibrate_parser(sub: Any) -> None:
    """The `recalibrate` subcommand."""
    p_recal = sub.add_parser(
        "recalibrate",
        help="Re-probe the embedder + run per-NS calibration immediately "
        "(otherwise this runs weekly via the recalibration worker).",
    )
    p_recal.set_defaults(func=_cmd_recalibrate)


def _sweep_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.dry_run:
        return reads("counts what a sweep would label")
    return writes("sweeps the cell's own rows: every org it touches is held")


def _repair_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.dry_run:
        return reads("counts the invariants a repair would fix")
    return writes("repairs the cell's own rows: every org it touches is held")
