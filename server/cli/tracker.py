"""The tracker operator commands for the `loom` CLI: probe, contract check,
duplicate-check fit and embedding reset."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import TYPE_CHECKING, Any

from server.cli._apply import add_apply_flags
from server.cli._ch import check_acceptance, dry_run_orgs, reads, run_connected

if TYPE_CHECKING:
    from server.tracker.api.models import DanglingEdges, TemplateReadiness


def tracker_org_of(args: argparse.Namespace) -> str:
    """The org a tracker command acts in: its `--org`, else the one org the tracker sources
    name, the operator's and the self-service ones (the registry's rows the command read
    first). Exits 2 when they name several, or none."""
    from server.tracker.domain import sources

    if getattr(args, "org", None):
        return str(args.org)
    named = {org for org, _ in sources.namespace_entries()}
    orgs = sorted(named | {ep.org for ep in sources.endpoints().values() if ep.org})
    if len(orgs) == 1:
        return orgs[0]
    print(
        "this deployment has tracker sources in several orgs; pass --org "
        f"(one of: {', '.join(orgs)})"
        if orgs
        else "no tracker source is configured; pass --org",
        file=sys.stderr,
    )
    raise SystemExit(2)


async def resolve_tracker_org(args: argparse.Namespace) -> None:
    """On a connected client, before a tracker command's work: read the registry's rows,
    which a new CLI process has not read, so a self-service source or namespace is known as
    the operator's are, then set `args.org` to the org the command acts in
    (`tracker_org_of`). The command checks the cell holds that org next: it connected
    declaring none, since the org is known only here."""
    from server.tracker.app import registry_sources

    await registry_sources.refresh_db_sources(force=True)
    args.org = tracker_org_of(args)


_ORG_HELP = (
    "the org of the tracker namespace (default: the one org the tracker sources name, the "
    "operator's and the self-service ones; required when they name several)"
)

# ----------------------------------------------------------------------
# loom tracker-probe — first contact with the tracker source


def _cmd_tracker_probe(args: argparse.Namespace) -> int:
    """Counts and the newest timestamp per upstream table per configured
    credential, the breaker states and each org's configured namespaces and
    repository routing — what the live source will serve before it serves it.
    Read-only."""
    import asyncio

    async def _run() -> int:
        from server.tracker.domain.namespaces import configured_namespaces, repo_namespaces
        from server.tracker.store.source import qa_intel

        try:
            out = await qa_intel.probe()
        finally:
            await qa_intel.close()
        namespaces: dict[str, dict[str, Any]] = {}
        for c in configured_namespaces():
            namespaces.setdefault(c.org, {})[c.namespace] = {
                "repos": list(c.repos),
                "restricted": c.restricted,
                "credential": c.credential,
            }
        out["routing"] = {org: repo_namespaces(org) for org in namespaces}
        out["namespaces"] = namespaces
        print(json.dumps(out, indent=2, default=str))
        return 0 if out.get("configured") else 1

    return asyncio.run(_run())


def register_tracker_probe(sub: Any) -> None:
    """`loom tracker-probe` on the operator CLI."""
    sub.add_parser(
        "tracker-probe",
        help="Read-only first contact with the tracker source: "
        "counts and newest timestamps per upstream table per credential, breaker states, "
        "each org's configured tracker namespaces.",
    ).set_defaults(func=_cmd_tracker_probe)


# ----------------------------------------------------------------------
# loom tracker-dupcheck-fit — refit tracker.duplicate_check's confidence on demand


def _cmd_tracker_dupcheck_fit(args: argparse.Namespace) -> int:
    """Replay the duplicate gold of one tracker namespace through the op's own
    path at each query's filing time, fit the logistic confidence, print the
    fit (coefficients, curve, holdout) and store it — the weekly leg of the
    tracker_links pass, run now. `--dry-run` fits and prints without writing."""

    async def _run(ch: Any) -> tuple[int, dict[str, Any]]:
        from server.llm import customer
        from server.tracker.app import dupcheck_fit as df
        from server.tracker.app.source import tracker_source
        from server.tracker.store.source import qa_intel

        await resolve_tracker_org(args)
        await check_acceptance(orgs=dry_run_orgs(args))
        org = str(args.org)
        src = tracker_source(org, args.namespace)

        def progress(done: int, total: int) -> None:
            if done % 25 == 0 or done == total:
                print(f"  replayed {done}/{total}", file=sys.stderr)

        # The replay embeds the org's issue text: its model calls name the org, so the
        # switch holds them and the command fails rather than send them.
        with customer.for_org(org, namespace=str(args.namespace or "")):
            out = await df.refit_namespace(
                src,
                df.state_repo(),
                org,
                args.namespace,
                force=True,
                write=not args.dry_run,
                negatives=args.negatives,
                progress=progress,
            )
        fit = dict(out.fit or {})
        shown = {k: v for k, v in fit.items() if k != "curve"}
        shown["curve"] = [
            pt for pt in fit.get("curve") or [] if round(pt["threshold"] * 100) % 10 == 0
        ]
        print(
            json.dumps(
                {"status": out.status, "detail": out.detail, "fit": shown}, indent=2, default=str
            )
        )
        await qa_intel.close()
        return 0 if out.status in ("written", "dry_run") else 1, fit

    code, fit = run_connected(_run, orgs=())  # the org is checked once resolved
    if args.out and fit:
        pathlib.Path(args.out).write_text(json.dumps(fit, indent=1, default=str))
    return code


def register_tracker_dupcheck_fit(sub: Any) -> None:
    """`loom tracker-dupcheck-fit` on the operator CLI."""
    p = sub.add_parser(
        "tracker-dupcheck-fit",
        help="Refit tracker.duplicate_check's calibrated confidence for one tracker namespace now: "
        "replays the duplicate gold at filing time, fits, stores the fit.",
    )
    p.add_argument("--namespace", required=True, help="the tracker namespace")
    p.add_argument("--org", default="", help=_ORG_HELP)
    p.add_argument(
        "--negatives",
        type=int,
        default=None,
        help="non-duplicates to sample (default LOOM_TRACKER_DUPCHECK_FIT_NEGATIVES)",
    )
    p.add_argument("--dry-run", action="store_true", help="fit and print, write nothing")
    p.add_argument("--out", default="", help="write the whole fit JSON here")
    p.set_defaults(func=_cmd_tracker_dupcheck_fit)


# ----------------------------------------------------------------------
# loom tracker-embed-reset — re-walk a tracker namespace's embedding window


def _cmd_tracker_embed_reset(args: argparse.Namespace) -> int:
    """Clear the tracker_embed pass's per-kind cursors for one tracker namespace, so
    the next pass reads the whole window again and re-embeds every item
    whose embedded text differs from the stored digest — the way a recipe
    change (`tracker_embed_body_chars`) reaches rows the incremental walk would
    never revisit. Unchanged digests are skipped, so this costs one full
    read and only the embeddings that actually changed."""

    async def _run(ch: Any) -> int:
        from server.tracker.app.embed_index import KINDS, cursor_state

        await resolve_tracker_org(args)
        await check_acceptance(orgs=dry_run_orgs(args))
        kinds = [k for k in KINDS if not args.kind or k == args.kind]
        state = cursor_state()
        for kind in kinds:
            before = await state.get(args.org, args.namespace, kind)
            if args.dry_run:
                print(f"{args.namespace}/{kind}: cursor {before} (dry run, kept)")
                continue
            await state.clear(args.org, args.namespace, kind)
            print(f"{args.namespace}/{kind}: cursor {before} → cleared")
        return 0

    return run_connected(_run, orgs=())  # the org is checked once resolved


def register_tracker_embed_reset(sub: Any) -> None:
    """`loom tracker-embed-reset` on the operator CLI."""
    p = sub.add_parser(
        "tracker-embed-reset",
        help="Clear the tracker_embed pass cursors of one tracker namespace so the next "
        "pass re-walks the window and re-embeds every item whose text recipe changed. "
        "Dry run by default (prints the cursors); --apply clears them.",
    )
    p.add_argument("--namespace", required=True, help="the tracker namespace")
    p.add_argument("--org", default="", help=_ORG_HELP)
    p.add_argument("--kind", default="", help="issue or pr (default: both)")
    add_apply_flags(p, writes="clear the cursors")
    p.set_defaults(func=_cmd_tracker_embed_reset)


# ----------------------------------------------------------------------
# loom tracker-contract-check — does a tracker source meet the record contract?


def _render_readiness(rows: list[TemplateReadiness]) -> list[str]:
    """How many templates are ready, then each template, and each part of a ready one,
    the source does not provide, with the inputs it needs."""
    lacking = [r for r in rows if r.status == "not_provided"]
    lines = [f"  templates: {len(rows) - len(lacking)} ready, {len(lacking)} not provided"]
    for r in rows:
        if r.status == "not_provided":
            lines.append(f"  not provided: {r.template}, it needs {', '.join(r.not_provided)}")
        elif r.status == "ready":
            lines.extend(
                f"  not provided: {r.template}, it needs {', '.join(miss)} (part {part})"
                for part, miss in r.parts_not_provided.items()
            )
    return lines


def _feature_line(d: dict[str, Any]) -> str:
    """Each feature, and for one not advertised, what the sample of each table held."""

    def one(name: str, on: bool) -> str:
        samples = d.get("feature_samples", {}).get(name, {})
        held = ", ".join(f"{t} {v}" for t, v in samples.items())
        return f"{name}={'yes' if on else 'no'}" + (f" ({held})" if held and not on else "")

    return "  features: " + ", ".join(one(k, v) for k, v in d["features"].items())


def _render_contract_report(rep: Any) -> list[str]:
    from server.tracker.app.sources import template_readiness

    d = rep.to_dict()
    lines = [f"{d['source']} ({d['database']}): {'OK' if d['ok'] else 'FAIL'} — {d['summary']}"]
    lines.append("  optional present: " + (", ".join(d["optional_present"]) or "-"))
    if d["optional_incomplete"]:
        lines.append(
            "  optional incomplete: "
            + ", ".join(f"{t} ({'; '.join(c)})" for t, c in d["optional_incomplete"].items())
        )
    if d["refused"]:
        lines.append("  optional refused to this credential: " + ", ".join(d["refused"]))
    if d["undescribed"]:
        lines.append("  optional not described (unknown): " + ", ".join(d["undescribed"]))
    lines.extend(_render_readiness(template_readiness(rep)))
    lines.extend(f"  current: {table} {text}" for table, text in d["current"].items())
    lines.append(_feature_line(d))
    return lines


def _render_audiences(checks: list[Any]) -> list[str]:
    """One line per restricted namespace of a source, then its unmatched containers and
    notes."""
    lines: list[str] = []
    for c in checks:
        if c.ok:
            lines.append(
                f"  audience {c.namespace}: OK (containers {c.containers}, values {c.values})"
            )
        else:
            lines.append(f"  audience {c.namespace}: FAIL, declares no audience; it serves nothing")
        if c.unmatched_containers:
            lines.append("    unmatched: " + ", ".join(c.unmatched_containers))
        lines.extend(f"    {note}" for note in c.notes)
    return lines


def _render_ids(basis: str, note: str, dangling: DanglingEdges) -> list[str]:
    """What item ids follow, then the dangling edges of the sample, or why they are
    unchecked."""
    lines = [f"  {note or f'ids follow {basis}'}"]
    if dangling.note:
        lines.append(f"  dangling edges: {dangling.note}")
        return lines
    reasons = ", ".join(f"{r} {n}" for r, n in sorted(dangling.by_reason.items()))
    lines.append(
        f"  dangling edges: {dangling.dangling} of {dangling.sampled} sampled"
        + (f" ({reasons})" if reasons else "")
    )
    return lines


def _checked_keys(args: argparse.Namespace) -> tuple[list[str], str] | None:
    """The keys of the sources `loom tracker-contract-check` reads, and the org its
    `--namespace` or `--source` is looked up in ("" for every org's sources); None, with
    the reason printed, when that org has no such namespace or source."""
    from server.tracker.domain import sources

    if only := getattr(args, "namespace", ""):
        org = tracker_org_of(args)
        entry = sources.namespace_entries_for(org).get(only)
        if entry is None:
            print(f"namespace {only!r} is not a tracker namespace of org {org!r}", file=sys.stderr)
            return None
        return [entry.source], org
    if getattr(args, "source", ""):
        org = tracker_org_of(args)
        key = sources.key_for(org, args.source)
        if key is None:
            print(f"{args.source!r} is not a tracker source of org {org!r}", file=sys.stderr)
            return None
        return [key], org
    return sorted(sources.endpoints()), ""


def _cmd_tracker_contract_check(args: argparse.Namespace) -> int:
    """Read each tracker source's schema, the operator's and the self-service ones,
    through its own credential and compare it with the record contract: required tables
    and columns, optional tables, feature columns and what a sample of their rows holds,
    which templates the source provides, what item ids follow, the edges of a
    sample whose end matches no item row, and whether each restricted namespace
    declares an audience. `--source` and `--namespace` name one of an org's
    (`tracker_org_of`); without them every org's sources are checked. Exit 0 when every
    checked source meets it and every restricted namespace has one, whatever
    templates it does not provide. Read-only."""
    import asyncio
    import time

    async def _run(ch: Any) -> int:
        from server.settings import settings
        from server.tracker.app import contract, registry_sources
        from server.tracker.app.sources import (
            audience_checks,
            dangling_edges,
            id_basis,
            template_readiness,
        )
        from server.tracker.domain import sources
        from server.tracker.store.source import qa_intel

        # A new CLI process has read no registry rows: the self-service sources are
        # looked up and checked as the operator's are.
        await registry_sources.refresh_db_sources(force=True)
        eps = sources.endpoints()
        only = getattr(args, "namespace", "")
        if (picked := _checked_keys(args)) is None:
            return 1
        keys, org = picked
        reports: dict[str, Any] = {}
        rc = 0
        try:
            for key in keys:
                ep = eps.get(key)
                if ep is None or not sources.credential_configured(key):
                    print(
                        f"{key}: not configured (endpoint or credential missing)",
                        file=sys.stderr,
                    )
                    rc = 1
                    continue
                try:
                    rep = await contract.check(key, ep.database)
                except Exception as e:  # noqa: BLE001 — the source did not answer
                    print(
                        f"{key} ({ep.database}): UNAVAILABLE — {type(e).__name__}: {e}",
                        file=sys.stderr,
                    )
                    rc = 1
                    continue
                entries = [
                    e
                    for e in sources.namespace_entries().values()
                    if not only or (e.org, e.namespace) == (org, only)
                ]
                deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
                # The operator reads every namespace's unmatched containers, and the
                # dangling edges
                checks, dangling = await asyncio.gather(
                    audience_checks(
                        key,
                        ep.database,
                        rep,
                        entries,
                        admin={e.namespace for e in entries},
                        deadline=deadline,
                    ),
                    dangling_edges(key, ep.database, rep, deadline=deadline),
                )
                basis, note = id_basis(rep)
                reports[key] = {
                    **rep.to_dict(),
                    "audiences": [c.model_dump() for c in checks],
                    "id_basis": basis,
                    "id_note": note,
                    "dangling_edges": dangling.model_dump(),
                }
                if getattr(args, "json", False):
                    reports[key]["readiness"] = [r.model_dump() for r in template_readiness(rep)]
                else:
                    print(
                        "\n".join(
                            _render_contract_report(rep)
                            + _render_ids(basis, note, dangling)
                            + _render_audiences(checks)
                        )
                    )
                rc = rc if rep.ok and all(c.ok for c in checks) else 1
        finally:
            await qa_intel.close()
        if getattr(args, "json", False):
            print(json.dumps(reports, indent=2, default=str))
        return rc

    return run_connected(_run, org_free=reads("reads the tracker source registry"))


def register_tracker_contract_check(sub: Any) -> None:
    """`loom tracker-contract-check` on the operator CLI."""
    p = sub.add_parser(
        "tracker-contract-check",
        help="Read-only: does each tracker source's schema meet the record contract "
        "(docs/features/tracker/record-contract.md)? Names missing tables / columns, "
        "optional tables present, feature columns, templates not provided, what item ids "
        "follow and the dangling edges of a sample. Exit 0 when every checked source meets "
        "it and every restricted namespace declares an audience.",
    )
    p.add_argument("--source", default="", help="check one source of the org by name")
    p.add_argument("--namespace", default="", help="check the source of one tracker namespace")
    p.add_argument("--org", default="", help=_ORG_HELP)
    p.add_argument("--json", action="store_true", help="machine-readable report")
    p.set_defaults(func=_cmd_tracker_contract_check)
