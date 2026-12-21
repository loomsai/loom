#!/usr/bin/env python3
"""Exposure adapter for stale-recall-bench.

Each note is stored with ``memory.set`` as a lesson about its file, tagged for the
indexed repository. Recall prints the notes whose code links the default
``retire_removed`` policy still serves: a lesson is left out only when every link
is ``missing``. ``changed``, ``moved`` and ``unresolved`` stay in the text, which is
what search does with them. The stored value is the excerpt, so a served note is
counted when the bench looks for that excerpt verbatim.

The adapter does not read the bench's stale or fresh labels. It needs a Loom
server whose code index is the checkout's repository (``loom code backfill``) and
whose ``memory_code_links`` worker is running. No model call.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# The bench aborts a recall longer than this (src/adapter.ts). Stay under it.
RECALL_CHAR_LIMIT = 6000
# States in the order memory.domain.code_change.worst walks, last is worst.
_STATE_ORDER = ("fresh", "moved", "changed", "unresolved", "missing")
_AGENT = "coding-agent"


def repo_tag(remote: str) -> str:
    """The ``repo:<id>`` tag a note is stored with, by this adapter's own reduction.

    Ten hex characters of sha256 over ``host/owner/name``, lower-cased, with the
    scheme, a login, a port and ``.git`` dropped. It reads a URL with a scheme and
    ``login@host:owner/name``, and for those it is the tag the server derives
    (``server.code.domain.index.remote.reference_tag``). It reads no remote-helper
    prefix, no host in brackets and no scheme whose name holds a digit, a ``.`` or a
    ``-``, reads digits after ``login@host:`` as a port, splits an owner or a name at
    a ``:``, and hashes the first three folders of a path on the machine, a value
    with nothing before the ``:`` that ends its host part whose first part then holds
    a ``:`` and a part that holds an ``@``, a ``?`` or a ``#``: for those the server
    derives another tag, or none.
    """
    text = re.sub(r"^[a-z+]+://", "", (remote or "").strip(), flags=re.I)
    text = re.sub(r"^[^@/]+@", "", text)
    text = re.sub(r":(\d+)?/", "/", text, count=1).replace(":", "/", 1)
    text = re.sub(r"\.git$", "", text.rstrip("/"), flags=re.I).rstrip("/").lower()
    parts = [part for part in text.split("/") if part]
    if len(parts) < 3:
        return ""
    digest = hashlib.sha256("/".join(parts[:3]).encode()).hexdigest()[:10]
    return "repo:" + digest


def memory_namespace(state_dir: str) -> str:
    """One memory namespace per bench case. The state directory's name is the case id."""
    slug = re.sub(r"[^a-z0-9]+", "-", os.path.basename(state_dir).lower()).strip("-")
    return f"notes-{slug}"[:128] or "notes"


def note_key(path: str, excerpt: str) -> str:
    digest = hashlib.sha256(f"{path}\0{excerpt}".encode()).hexdigest()[:16]
    return f"code/note/{digest}"


def served(links: list[dict[str, Any]]) -> bool:
    """Whether ``retire_removed`` still serves a lesson with these links.

    Search leaves a lesson out only when every link is ``missing``. A lesson
    with no link, or with a ``pending`` or ``unresolved`` one, stays: those are
    not evidence the code is gone. ``changed`` and ``moved`` are flagged, not dropped.
    """
    states = [str(link.get("state") or "") for link in links]
    return not states or any(state != "missing" for state in states)


def worst_state(links: list[dict[str, Any]]) -> str:
    states = {str(link.get("state") or "") for link in links}
    found = [state for state in _STATE_ORDER if state in states]
    return found[-1] if found else ""


def recall_text(rows: list[dict[str, Any]]) -> str:
    """The session text. Each served value is the excerpt, so the bench can see it.

    A line names a state only when it is not ``fresh``: a fresh link asks nothing
    of the reader, and a ``memory.for_file`` line is the same. Missing lessons
    are absent, not quoted in a withheld list.
    """
    lines = ["# Code-linked notes"]
    for row in rows:
        links = row.get("links") or []
        if not served(links):
            continue
        value = row.get("value")
        if not isinstance(value, str) or not value:
            continue
        state = worst_state(links)
        label = f" (code {state})" if state and state != "fresh" else ""
        lines.append(f"- {row.get('path', '')}: {value}{label}")
    text = "\n".join(lines)
    if lines:
        text += "\n"
    if len(text) > RECALL_CHAR_LIMIT:
        raise SystemExit(
            f"recall is {len(text)} characters; the bench limit is {RECALL_CHAR_LIMIT}"
        )
    return text


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name, default).strip()
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def _base_url() -> str:
    return _env("LOOM_BASE_URL").rstrip("/")


def _org() -> str:
    return os.environ.get("LOOM_ORG", "bench").strip() or "bench"


def _code_namespace() -> str:
    return os.environ.get("LOOM_CODE_NAMESPACE", "code-sphinx").strip() or "code-sphinx"


def _post(op: str, body: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps(body).encode()
    request = urllib.request.Request(
        f"{_base_url()}/v1/{op}",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"{op} failed: HTTP {exc.code} {detail}") from exc


def _identity(namespace: str) -> dict[str, str]:
    return {"org": _org(), "namespace": namespace, "agent": _AGENT}


def _checkout_remote() -> str:
    configured = os.environ.get("LOOM_REPO_REMOTE", "").strip()
    if configured:
        return configured
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise SystemExit("LOOM_REPO_REMOTE is unset and this checkout has no origin")
    return result.stdout.strip()


def _index_status(*, brief: bool) -> dict[str, Any]:
    return _post(
        "code.index_status",
        {"org": _org(), "namespace": _code_namespace(), "brief": brief},
    )


def _git_head() -> str:
    # brief drops the state map. git_head is still on the response, and it can
    # trail the row by code_status_ttl_s: the status is cached.
    return str(_index_status(brief=True).get("git_head") or "")


def _links_checked() -> str:
    # brief clears `state`, which is where memory_links_checked is published.
    state = _index_status(brief=False).get("state") or {}
    row = state.get("memory_links_checked") or {}
    return str(row.get("value") or "")


def _index_at(revision: str) -> None:
    """Backfill the code index at ``revision`` unless it is already there.

    ``--no-edges-second-pass`` skips the call-graph repair. Link state is read
    from definitions, which the index phase writes. ``code.index_status`` can
    answer the previous head for ``code_status_ttl_s`` after the write, so a
    mismatch is polled out rather than treated as a failed backfill.
    """
    if _git_head() == revision:
        return
    command = [
        os.environ.get("LOOM_BIN", "loom"),
        "code",
        "backfill",
        "--org",
        _org(),
        "--namespace",
        _code_namespace(),
        "--commit",
        revision,
        "--no-fetch",
        "--no-edges-second-pass",
        "--concurrency",
        os.environ.get("LOOM_STALE_RECALL_BACKFILL_CONCURRENCY", "8"),
    ]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(
            "loom code backfill failed:\n" + (result.stderr or result.stdout or "").strip()[-2000:]
        )
    wait = float(os.environ.get("LOOM_STALE_RECALL_STATUS_WAIT", "35"))
    if not _wait(lambda: _git_head() == revision, wait, "git_head"):
        raise SystemExit(f"index head is {_git_head()}, not {revision}")


def _wait(predicate: Any, seconds: float, what: str) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            print(f"loom adapter: timed out waiting for {what}", file=sys.stderr)
            return False
        time.sleep(1)


def _links_of(namespace: str, key: str) -> list[dict[str, Any]]:
    row = _post("memory.get", {**_identity(namespace), "memory_key": key})
    links = row.get("code") or []
    return links if isinstance(links, list) else []


def _write_note(namespace: str, tag: str, note: dict[str, Any]) -> str:
    path, excerpt = str(note["path"]), str(note["excerpt"])
    key = note_key(path, excerpt)
    _post(
        "memory.set",
        {
            **_identity(namespace),
            "memory_key": key,
            "value": excerpt,
            "files": [path],
            "tags": [tag] if tag else [],
            "source_resource_id": path,
        },
    )
    return key


def _record(payload: dict[str, Any]) -> None:
    print(json.dumps(payload), file=sys.stderr)
    path = os.environ.get("LOOM_STALE_RECALL_OUT", "").strip()
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")


def _state_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"notes": len(rows), "served": 0, "withheld_missing": 0, "unlinked": 0}
    for state in _STATE_ORDER:
        counts[state] = 0
    for row in rows:
        links = row.get("links") or []
        if served(links):
            counts["served"] += 1
        else:
            counts["withheld_missing"] += 1
        if not links:
            counts["unlinked"] += 1
        state = worst_state(links)
        if state:
            counts[state] += 1
    return counts


def ingest(payload: dict[str, Any], namespace: str, revision: str) -> None:
    tag = repo_tag(_checkout_remote())
    if not tag:
        raise SystemExit("the checkout remote is not host/owner/name, so no repo tag")
    _index_at(revision)
    notes = payload.get("notes") or []
    keys = [_write_note(namespace, tag, note) for note in notes]
    linked = 0

    def _ready() -> bool:
        nonlocal linked
        linked = sum(1 for key in keys if _links_of(namespace, key))
        return linked == len(keys)

    # The link worker waits memory_code_links_settle_seconds (at least 10) after
    # the write, then one interval. Empty code means it has not linked yet.
    if keys:
        _wait(_ready, float(os.environ.get("LOOM_STALE_RECALL_LINK_TIMEOUT", "50")), "code links")
    _record(
        {
            "step": "ingest",
            "namespace": namespace,
            "revision": revision,
            "notes": len(keys),
            "linked": linked,
            "repo_tag": tag,
        }
    )
    # An unlinked note is served. Exiting keeps a slow worker from being scored.
    if linked != len(keys):
        raise SystemExit(
            f"{linked} of {len(keys)} notes linked; the memory_code_links worker did not finish"
        )


def _rows(namespace: str) -> list[dict[str, Any]]:
    offset = 0
    entries: list[dict[str, Any]] = []
    while True:
        listed = _post(
            "memory.list",
            {
                **_identity(namespace),
                "agent": "*",
                "prefix": "code/note/",
                "limit": 100,
                "offset": offset,
            },
        )
        page = listed.get("entries") or []
        entries.extend(page)
        if not listed.get("truncated"):
            break
        step = int(listed.get("rows_read") or 0)
        if step <= 0:
            raise SystemExit("memory.list said the page was truncated and named no next offset")
        offset += step
    rows = []
    for entry in entries:
        key = str(entry.get("memory_key") or "")
        got = _post("memory.get", {**_identity(namespace), "memory_key": key})
        value = got.get("value")
        links = got.get("code") or []
        path = ""
        files = got.get("files") or []
        if files:
            path = str(files[0])
        elif got.get("source_resource_id"):
            path = str(got["source_resource_id"])
        rows.append(
            {
                "key": key,
                "path": path,
                "value": value,
                "links": links if isinstance(links, list) else [],
            }
        )
    rows.sort(key=lambda row: row["key"])
    return rows


def recall(namespace: str, revision: str) -> str:
    _index_at(revision)

    def _caught_up() -> bool:
        return _git_head() == revision and _links_checked() == revision

    caught_up = _wait(
        _caught_up,
        float(os.environ.get("LOOM_STALE_RECALL_LINK_TIMEOUT", "50")),
        "memory_links_checked",
    )
    rows = _rows(namespace)
    _record(
        {
            "step": "recall",
            "namespace": namespace,
            "revision": revision,
            "links_checked": caught_up,
            **_state_counts(rows),
        }
    )
    if not caught_up:
        raise SystemExit(f"memory links were not checked at {revision}")
    return recall_text(rows)


def main() -> None:
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    payload = json.load(sys.stdin)
    state = _env("STALE_RECALL_STATE")
    revision = _env("STALE_RECALL_REVISION")
    namespace = memory_namespace(state)
    if step == "ingest":
        ingest(payload, namespace, revision)
    elif step == "recall":
        sys.stdout.write(recall(namespace, revision))
    else:
        raise SystemExit(f"usage: {sys.argv[0]} ingest|recall")


if __name__ == "__main__":
    main()
