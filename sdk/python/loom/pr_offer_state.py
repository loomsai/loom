"""The offer state `loom pr decisions` and the coding plugins share,
`~/.loom/pr-decisions.json`: for each PR, the `offer_hash` of `decision.pr_block` last
offered or applied, so a plugin offers a PR's block once per change of its decisions.

The file maps `<host/owner/name>#<n>` to `{"hash": "<12 hex or ''>", "at": "<ISO-8601
UTC>"}`. Only an `offer_hash` goes in: it is computed from the runs an offer also reads
(the PR's linked runs and the session's run), so a stored hash and the next offer's
compare equal while nothing changed. A file that does not parse reads as empty and is
rewritten whole by the next `remember`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from loom._files import write_atomic

STATE_PATH: Final = Path.home() / ".loom" / "pr-decisions.json"
PRUNE_DAYS: Final = 90


def remember(repo: str, n: int, hash_: str) -> None:
    """Store `hash_` for PR `n` of `repo` with the time now, and drop the entries older
    than PRUNE_DAYS or unreadable. The file is replaced whole, readable by this user
    only."""
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=PRUNE_DAYS)
    kept = {
        key: entry
        for key, entry in _entries().items()
        if (at := _at(entry)) is not None and at > cutoff
    }
    kept[f"{repo}#{n}"] = {"hash": hash_, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    STATE_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = json.dumps(kept, indent=2, sort_keys=True) + "\n"
    write_atomic(STATE_PATH, text.encode("utf-8"), mode=0o600)


def _entries() -> dict[str, object]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _at(entry: object) -> datetime | None:
    """When an entry was stored; None when it names no time."""
    if not isinstance(entry, dict):
        return None
    try:
        at = datetime.fromisoformat(str(entry.get("at")))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)
