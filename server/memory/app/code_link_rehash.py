"""Re-hashing code-memory links after the fingerprint rules change."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from server.code.app import memory_links as code
from server.code.app.anchor_follow import baseline_source
from server.code.app.anchor_reads import RepoReads, link_of
from server.code.domain.anchor import NO_BASELINE, cited_fingerprint, recheck
from server.code.domain.anchor_rows import Former
from server.code.domain.declaration import fingerprint_version
from server.memory.app import code_link_pass as link_pass
from server.memory.app import code_link_policy as policy
from server.memory.app import code_links as links
from server.memory.store import code_links as store
from server.memory.store.code_links import LinkRow

# links re-fingerprinted per write after the fingerprint rules or grammars changed
_REFINGERPRINT_PAGE = 500


async def refingerprint(org: str, cns: str, files: RepoReads, result: link_pass.PassResult) -> None:
    """Re-hash the links hashed under other rules or grammars than these, a page at a
    time, each page written as it is done. A link whose old text does not parse stays
    under its rules, out of rechecks and policies, and is reported."""
    version = fingerprint_version()
    after: tuple[str, ...] | None = None
    failed: set[str] = set()
    while True:
        rows, nxt = await store.stale_fingerprints(
            org, cns, version, after=after, limit=_REFINGERPRINT_PAGE
        )
        cited = await links.cited(org, [a["memory_id"] for a in rows if not a["qualified_name"]])
        rehashed = []
        for a in rows:
            try:
                if a["qualified_name"]:
                    fields = await _rehashed(a, files)
                else:
                    fields = await _file_rehashed(a, cited.get(a["memory_id"], []), files)
            except code.ParseFailed as e:
                failed.add(e.path)
                continue
            rehashed.append((a, fields, _owes(a, fields)))
        revised = await policy.revised_namespaces([a for a, _, owed in rehashed if owed])
        out = []
        for a, fields, owed in rehashed:
            if owed or "state" in fields:
                fields["policy_due"] = int(owed and (a["org"], a["namespace"]) in revised)
            out.append(
                store.link_row(a, follows=a["version"], fingerprint_version=version, **fields)
            )
        await store.insert(out)
        result.rechecked += len(out)
        if (after := nxt) is None:
            break
    if failed:
        result.errors.append(f"re-hash {org}/{cns}: did not parse: {', '.join(sorted(failed))}")


async def _rehashed(a: LinkRow, files: RepoReads) -> dict[str, Any]:
    """A symbol link's hashes, former baselines included, re-hashed under the current
    rules from the commits they were taken at, its judgement dropped, and its state set
    by what these rules see between the checked text and the baseline. No hash is ever
    compared with one made under other rules (`docs/concepts/memory.md`)."""

    async def read_at(commit: str, path: str, qualified_name: str) -> tuple[str, str] | None:
        """The definition's (hash, exact shape) at `commit`, ('', '') when it is not there;
        None when the mirror lost the commit."""
        if not commit or not await files.has(commit):
            return None
        found = await files.defs(commit, path, qualified_name)
        return (found[0].body_hash, found[0].shape.exact) if found else ("", "")

    link = link_of(a)
    anchored = await read_at(a["anchored_commit"], link.anchored_path, link.anchored_name)
    checked = await read_at(a["checked_commit"], link.read_path, link.qualified_name)
    out: dict[str, Any] = {
        "anchored_hash": anchored[0] if anchored else "",
        "checked_hash": checked[0] if checked else "",
        "judged_hash": "",
        "former": [
            f | {"hash": found[0] if (found := await read_at(*_baseline_of(f))) else ""}
            for f in a["former"]
        ],
    }
    # a check that matched the baseline read its text; else the text the baseline was
    # taken from, while these rules still see the rename that moved it as one
    rebased = await read_at(*baseline_source(a)) if a["baseline_commit"] else None
    if link.matched_baseline() and checked is not None and _agree(anchored, checked):
        out["body_hash"] = checked[0] or out["anchored_hash"]
    elif rebased is not None and rebased[0] and _agree(anchored, rebased):
        out["body_hash"] = rebased[0]
    elif out["anchored_hash"]:
        out |= {"body_hash": out["anchored_hash"], "baseline_commit": ""}
    else:
        # no baseline text left to hash: a link that matched it adopts what the next
        # check finds, a changed one stays changed
        out |= {"body_hash": "" if link.matched_baseline() else NO_BASELINE, "baseline_commit": ""}
    baseline = out["body_hash"]
    if a["state"] in ("fresh", "moved") and out["checked_hash"] not in ("", baseline):
        # these rules see a change the old ones did not
        out |= {"state": "changed", "changed_since": a["checked_commit"]}
    elif a["state"] == "changed" and not link.carried and out["checked_hash"] == baseline != "":
        # nor one they did: the checked text is the anchored one under these rules
        state = "moved" if link.moved_from_anchor(link.read_path, link.qualified_name) else "fresh"
        out |= {"state": state, "changed_since": "", "suggestion": ""}
    return out


async def _file_rehashed(a: LinkRow, names: Sequence[str], files: RepoReads) -> dict[str, Any]:
    """A file link's hashes under the current rules: those of the lines that hold one of
    `names`, which its memory cites, at the commit it was written at and at the one it
    was last read at, and the state they give. One written against no cited line keeps
    the first it took. One whose written lines cannot be read takes the lines last read
    when it matched them, and stays changed when it did not. One whose last read lines
    cannot be read keeps its state, as a symbol link does."""

    async def cited_at(commit: str, path: str) -> str | None:
        """The fingerprint of the cited lines of `path` at `commit`, '' when it holds
        none; None when the mirror lost the commit or the commit has no such file."""
        file = await files.at(commit, path) if commit and await files.has(commit) else None
        # matching lines is CPU work: off the loop
        return await asyncio.to_thread(cited_fingerprint, file.lines, names) if file else None

    link = link_of(a)
    written = await cited_at(a["anchored_commit"], link.anchored_path) or ""
    first = written or await cited_at(a["baseline_commit"], a["baseline_path"]) or ""
    read = await cited_at(a["checked_commit"], link.path)
    checked = read or ""
    adopts_checked = not first and link.matched_baseline()
    baseline = first or (checked if adopts_checked else NO_BASELINE)
    out = {"anchored_hash": written, "body_hash": baseline, "checked_hash": checked}
    if adopts_checked and checked:
        # the next re-hash reads the baseline where this one took it
        out |= {"baseline_commit": a["checked_commit"], "baseline_path": link.path}
    # a file that is gone stays gone; lines that cannot be read show no change
    if a["state"] != "missing" and read is not None:
        after = recheck(
            replace(link, body_hash=baseline),
            path_now=link.path,
            cited=checked,
            head=a["checked_commit"],
        )
        if after.state != a["state"]:
            out |= {"state": after.state, "changed_since": after.changed_since}
    return out


def _baseline_of(f: Former) -> tuple[str, str, str]:
    """(commit, path, qualified name) of the text former identity `f`'s baseline hashes."""
    return f["baseline_commit"], f["baseline_path"], f["baseline_name"]


def _owes(a: LinkRow, fields: dict[str, Any]) -> bool:
    """A re-hash leaves link `a` due for its policy, as a recheck would: it newly reads
    changed, or stays changed and was judged (a re-hash drops every judgement). A file
    link is never due."""
    if not a["qualified_name"] or fields.get("state", a["state"]) != "changed":
        return False
    return "state" in fields or (bool(fields) and bool(a["judged_hash"]))


def _agree(anchored: tuple[str, str] | None, checked: tuple[str, str]) -> bool:
    """Whether the checked text is still the anchored one under the current rules: the
    same hash or the same rename shape. True when either side cannot be read."""
    if not checked[0] or not anchored or not anchored[0]:
        return True
    return anchored[0] == checked[0] or anchored[1] == checked[1] != ""
