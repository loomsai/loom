"""`loom instructions sync`: one instruction file, rendered into the files other coding
agents read.

  loom instructions sync --client copilot,cursor            # dry run: each file's diff
  loom instructions sync --client copilot,cursor --apply    # write them, save the clients
  loom instructions sync --apply                            # again, after the source changed
  loom instructions sync --check                            # in CI: exit 1 when a copy drifted

The source (`--source`, default AGENTS.md) is rendered without Loom's setup block and
without a block this command generated from another file, and written into each target
as one block between a `<!-- loom-sync: generated from … -->` line, which names the
source and the hash of its words, and `<!-- loom-sync: end -->`. The targets:
CLAUDE.md for claude-code, .github/copilot-instructions.md for copilot,
.cursor/rules/loom-sync.mdc (the whole file, applied to every request) for cursor, and
GEMINI.md for gemini. Codex reads AGENTS.md itself. Text outside the block stays byte for
byte, and the block goes below Loom's setup block and lesson lines.

A client that already reads the source gets no copy, and the line says why: a CLAUDE.md
or GEMINI.md that imports the source (`@AGENTS.md`) or holds its text, a GEMINI.md where
.gemini/settings.json names the source in `context.fileName`, and a CLAUDE.md where
Claude Code reads AGENTS.md because no CLAUDE.md holds text.

`--apply` saves the source and the clients in .loom/instructions.toml, which later runs
and `--check` read: commit it with the copies. `--client` replaces the saved clients, and
a client left out loses its block. `--check` writes nothing; it names each copy that
drifted, the source to edit and the command to run.

Exit 0 when done, also for a dry run and a clean check; 1 when `--check` found drift; 2
when the command refused, and then nothing was written, or a write failed, which leaves
each file old or new. It reads and writes files only: no server, no sign-in.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import posixpath
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loom import cli_apply
from loom import instruction_sync as sync
from loom._files import write_atomic

_MOVE_REASON = "Loom's setup block or a lesson line came after it"
_DONE = {
    "write": "wrote",
    "update": "updated",
    "move": "moved",
    "remove": "removed",
    "delete": "deleted",
}


@dataclass
class FilePlan:
    path: str
    client: str
    before: str | None  # without a byte order mark; None: no file
    after: str | None  # None: the file is deleted
    action: str  # write, update, move, remove, delete, unchanged, skip
    reason: str = ""
    drift: tuple[sync.Drift, ...] = ()
    bom: bool = False
    refusal: str = ""  # why a run that writes refuses: the target is malformed or foreign


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "instructions",
        help="render one instruction file into the files other coding agents read",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    s = actions.add_parser(
        "sync",
        help="write the copies of the source, or check them for drift",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument(
        "--source",
        metavar="PATH",
        help="the file to render, from the repository root (default: the saved one, else "
        "AGENTS.md)",
    )
    s.add_argument(
        "--client",
        action="append",
        metavar="LIST",
        help="comma-separated targets, repeatable: claude-code, copilot, cursor, gemini; "
        "replaces the saved clients",
    )
    cli_apply.add_apply_flags(
        s, sends="write the files", dry_run="print each change as a diff, write nothing"
    )
    s.add_argument(
        "--check",
        action="store_true",
        help="write nothing; name each copy that drifted and exit 1 if one did",
    )
    s.add_argument(
        "--root",
        metavar="DIR",
        help="the repository root (default: the nearest folder above holding .git)",
    )
    s.add_argument("--json", action="store_true", help="print one JSON object instead of text")


def repo_root(start: Path) -> Path:
    """The nearest folder from `start` up that holds `.git`, else `start`."""
    start = start.resolve()
    return next((d for d in (start, *start.parents) if (d / ".git").exists()), start)


def _path(root: Path, rel: str) -> Path:
    """`root / rel`, refused when it leaves the root, as a drive does on Windows, or a
    symbolic link on the way would lead elsewhere or loops."""
    path = root / rel
    try:
        resolved = path.resolve()
    except RuntimeError:  # a link loop, before Python 3.13
        resolved = None
    if resolved != path or not path.is_relative_to(root):
        raise sync.SyncRefused(sync.link_refused(rel))
    return path


def read_target(root: Path, rel: str) -> tuple[str | None, bool]:
    """(text without a byte order mark, whether it had one); None for no file. Refuses a
    link, a file over `MAX_BYTES` and one that is not UTF-8."""
    try:
        with _path(root, rel).open("rb") as f:
            data = f.read(sync.MAX_BYTES + 1)
    except FileNotFoundError:
        return None, False
    if len(data) > sync.MAX_BYTES:
        raise sync.SyncRefused(f"{rel} is over 1 MiB")
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise sync.SyncRefused(f"{rel} is not UTF-8 text") from None
    return text.removeprefix(sync.BOM), text.startswith(sync.BOM)


def _peek(root: Path, rel: str) -> tuple[str | None, bool]:
    """`read_target` for the target of a client this run does not write: one it cannot read
    holds no block."""
    try:
        return read_target(root, rel)
    except (sync.SyncRefused, OSError):
        return None, False


def _deciding(root: Path, rel: str) -> str | None:
    """The text of a file that decides a double load (`sync.DECIDING`), as the lint reads
    it: through a link in its folder to a file inside the root, which a client follows,
    and decoded with U+FFFD for a stray byte. `sync.UNREAD` when it cannot be read, None
    for no file."""
    try:
        _path(root, posixpath.dirname(rel))  # a linked folder on the way is not followed
        if (root / rel).is_symlink():
            target = sync.link_target(rel, os.readlink(root / rel))
            if target is None:
                return sync.UNREAD
            rel = target
        with _path(root, rel).open("rb") as f:
            data = f.read(sync.MAX_BYTES + 1)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    except (sync.SyncRefused, OSError):
        return sync.UNREAD
    if len(data) > sync.MAX_BYTES:
        return sync.UNREAD
    return data.decode(errors="replace").removeprefix(sync.BOM)


def _plan(
    target: sync.Target, bom: bool, source: str, body: str | None, clients: tuple[str, ...]
) -> FilePlan | None:
    """What a run does to one target; None for a file that is not one and holds no block."""
    text, block, kinds = target.text, target.block, {d.kind for d in target.drift}
    if target.client not in clients and not kinds:
        return None
    plan = FilePlan(
        target.path, target.client, text, text, "unchanged", drift=target.drift, bom=bom
    )
    if kinds & {"malformed", "foreign"}:
        plan.refusal = f"{target.path}: {target.drift[0].message}"
        return plan
    if text and block and kinds & {"orphan", "redundant"}:
        rest = "" if target.client == "cursor" else sync.without_span(text, block.start, block.end)
        # A file left with only blank lines held nothing but the block: it is deleted.
        plan.after = rest if rest.strip() else None
        plan.action = "remove" if plan.after is not None else "delete"
        plan.reason = target.skip or f"{target.client} is no longer a target"
    elif target.skip:
        plan.action, plan.reason = "skip", target.skip
    elif kinds and body is not None:
        if target.client == "cursor":
            plan.after = sync.cursor_file(source, body)
        else:
            plan.after = sync.placed(text or "", sync.block_text(source, body), block)
        plan.action = "write" if block is None else "move" if "order" in kinds else "update"
    return plan


def plan_files(
    root: Path, source: str, body: str | None, clients: tuple[str, ...]
) -> list[FilePlan]:
    """Every target's plan, read before anything is written. A configured target is read
    whole or refused, another target is skipped when it cannot be read, and a file that
    decides a double load is read through a link (`_deciding`)."""
    mine = {sync.CLIENTS[c] for c in clients}
    paths = sync.CLIENTS.values()
    read = {rel: (read_target if rel in mine else _peek)(root, rel) for rel in paths}
    files = {rel: text for rel, (text, _) in read.items() if text is not None}
    files |= {rel: text for rel in sync.DECIDING if (text := _deciding(root, rel)) is not None}
    plans = (
        _plan(target, read[target.path][1], source, body, clients)
        for target in sync.targets(files, source, body, clients)
    )
    return [p for p in plans if p]


def run(args: argparse.Namespace, base_url: str | None = None) -> int:
    """`loom instructions sync`: the exit code. A refusal prints its line and exits 2.
    The command calls no server, so `base_url` is not read."""
    try:
        return _sync(args)
    except (sync.SyncRefused, OSError) as e:
        print(f"loom instructions: {e}", file=sys.stderr)
        return 2


def _wanted(args: argparse.Namespace, root: Path) -> tuple[sync.Config, sync.Config | None]:
    """(the source and clients of this run, the saved ones; None for no saved file): flags
    over the saved file. A saved file that does not parse is refused unless `--client`
    names the clients again, as the refusal says: then `--apply` writes it anew, with the
    saved source when that one holds."""
    text, _ = read_target(root, sync.CONFIG_PATH)
    try:
        saved = sync.parse_config(text) if text is not None else None
        source = saved.source if saved else sync.DEFAULT_SOURCE
    except sync.ConfigRefused as e:
        if not args.client:
            raise
        saved, source = None, e.source
    named = [c.strip() for flag in args.client or () for c in flag.split(",") if c.strip()]
    wanted = sync.config(
        args.source or source, named if args.client else (saved.clients if saved else ())
    )
    return wanted, saved


def _sync(args: argparse.Namespace) -> int:
    if args.check and not args.dry_run:
        raise sync.SyncRefused("--check reads only; drop --apply")
    root = Path(args.root).resolve() if args.root else repo_root(Path.cwd())
    if root == Path.home().resolve():
        raise sync.SyncRefused(
            "the repository root is your home folder; run it inside a repository"
        )
    wanted, saved = _wanted(args, root)
    mode = "check" if args.check else "dry_run" if args.dry_run else "apply"
    if not wanted.clients and mode != "check":
        raise sync.SyncRefused(
            f"nothing configured; name the clients with --client ({', '.join(sync.CLIENTS)})"
        )
    # With no client the source is copied nowhere: only an orphaned block can drift.
    text = read_target(root, wanted.source)[0] if wanted.clients else None
    body, notes = sync.render(wanted.source, text) if text is not None else (None, [])
    if body is None and mode != "check":
        raise sync.SyncRefused(
            f"{wanted.source} is missing; restore it, or name another source with --source"
        )
    for note in notes:
        print(note, file=sys.stderr)
    plans = plan_files(root, wanted.source, body, wanted.clients)
    digest = sync.digest(body) if body is not None else ""
    if mode == "check":
        return _check(args, root, wanted, saved, digest, plans)
    if refusal := next((p.refusal for p in plans if p.refusal), ""):
        raise sync.SyncRefused(refusal)
    save = wanted != saved
    for p in plans:
        if mode == "apply" and p.after != p.before:
            path = _path(root, p.path)
            if p.after is None:
                path.unlink()
            else:
                write_atomic(path, ((sync.BOM if p.bom else "") + p.after).encode())
        if not args.json:
            print(_line(p, wanted.source, digest, dry=mode == "dry_run"))
            if mode == "dry_run":
                sys.stdout.writelines(_diff(p))
    if save and mode == "apply":
        write_atomic(_path(root, sync.CONFIG_PATH), sync.config_text(wanted).encode())
    if args.json:
        print(json.dumps(_summary(root, wanted, digest, mode, plans), indent=2))
        return 0
    if save:
        verb = "would save" if mode == "dry_run" else "saved"
        clients = ", ".join(wanted.clients)
        print(f"{sync.CONFIG_PATH}: {verb} (source {wanted.source}; clients {clients})")
    if mode == "dry_run" and (save or any(p.after != p.before for p in plans)):
        print("dry run: nothing was written; re-run with --apply to write it")
    return 0


def _check(
    args: argparse.Namespace,
    root: Path,
    wanted: sync.Config,
    saved: sync.Config | None,
    digest: str,
    plans: list[FilePlan],
) -> int:
    """Print each drifted copy and what to run: exit 1 when one drifted."""
    drifted = [p for p in plans if p.drift]
    if args.json:
        print(json.dumps(_summary(root, wanted, digest, "check", plans), indent=2))
    elif drifted:
        source = wanted.source
        for p in drifted:
            print("\n".join(f"{p.path}: {d.message}" for d in p.drift))
        if wanted.clients:
            print(
                f"{len(drifted)} file(s) drift from {source}. Edit {source} if needed, then "
                f"run: {sync.COMMAND} (without Loom: pip install clickhouse-loom, then "
                f"python -m {sync.COMMAND})."
            )
        else:
            # Only an orphaned block drifts, and `--apply` refuses with no client.
            print(
                f"{len(drifted)} file(s) hold a generated block {sync.CONFIG_PATH} does not "
                "name. Delete it, or name the clients: loom instructions sync --client "
                "<clients> --apply"
            )
    elif not wanted.clients:
        # A saved file that does not parse is refused unless `--client` is given.
        state = "names no client" if saved else "is missing"
        print(f"nothing configured: {sync.CONFIG_PATH} {state}")
    else:
        print(f"instruction copies match {wanted.source} (sha256:{digest})")
    return 1 if drifted else 0


def _line(p: FilePlan, source: str, digest: str, *, dry: bool) -> str:
    """What a run did or would do to one file."""
    if p.action == "unchanged":
        return f"{p.path}: up to date"
    if p.action == "skip":
        return f"{p.path}: skipped, {p.reason}"
    block = f"the generated block ({source}, sha256:{digest})"
    what = {
        "write": block,
        "update": block,
        "move": f"the generated block to the end ({_MOVE_REASON})",
        "remove": f"the generated block ({p.reason})",
        "delete": f"({p.reason})",
    }[p.action]
    return f"{p.path}: {f'would {p.action}' if dry else _DONE[p.action]} {what}"


def _diff(p: FilePlan) -> list[str]:
    lines = difflib.unified_diff(
        (p.before or "").splitlines(keepends=True),
        (p.after or "").splitlines(keepends=True),
        f"a/{p.path}",
        f"b/{p.path}",
    )
    return [line if line.endswith("\n") else line + "\n" for line in lines]


def _summary(
    root: Path, wanted: sync.Config, digest: str, mode: str, plans: list[FilePlan]
) -> dict[str, Any]:
    return {
        "root": str(root),
        "source": wanted.source,
        "digest": digest,
        "clients": list(wanted.clients),
        "mode": mode,
        "files": [
            {
                "path": p.path,
                "client": p.client,
                "action": p.action,
                "reason": p.reason,
                "drift": [{"kind": d.kind, "message": d.message} for d in p.drift],
            }
            for p in plans
        ],
        "drifted": sum(1 for p in plans if p.drift),
    }
