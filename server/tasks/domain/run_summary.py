"""A run's change summary and requirements as `loom.agent_runs` stores them: JSON text.

`summary` holds `{"done": str, "dropped": [str]}`, or '' when the run has none; one that
session briefs wrote also holds `"from_brief": true`. `requirements` holds
`[{"id": str, "text": str}]`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# A summary's bounds: what the run did, and up to five things it set out to do and dropped.
DONE_CHARS = 800
DROPPED_CHARS = 200
DROPPED_ITEMS = 5
# A requirement's text bound.
REQUIREMENT_CHARS = 300
# Marks a summary session briefs wrote: a later save under the run adds to it, and a
# summary `run.complete` sent, which carries no mark, is never changed by a save.
FROM_BRIEF = "from_brief"


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def requirements_json(requirements: Iterable[Mapping[str, Any]]) -> str:
    """The stored form of `requirements`, each a `{id, text}` mapping."""
    return _dumps([{"id": r["id"], "text": r.get("text", "")} for r in requirements])


def stored_requirements(stored: object) -> list[dict[str, str]]:
    """The `{id, text}` requirements `stored` holds (`requirements_json`), any without an
    id left out; none for '' and for a value that does not parse."""
    try:
        items = json.loads(str(stored)) if stored else []
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [
        {"id": str(r["id"]), "text": str(r.get("text") or "")}
        for r in items
        if isinstance(r, dict) and r.get("id")
    ]


def summary_json(summary: Mapping[str, Any], *, from_brief: bool = False) -> str:
    """The stored form of a `{done, dropped}` summary; '' for one that says nothing."""
    done, dropped = str(summary.get("done") or ""), list(summary.get("dropped") or [])
    if not (done or dropped):
        return ""
    return _dumps({"done": done, "dropped": dropped, **({FROM_BRIEF: True} if from_brief else {})})


def _brief_written(stored: str) -> dict[str, Any] | None:
    """The stored summary `stored` as briefs wrote it: {} for none, None for one they did
    not write (a close's, or a value that does not parse)."""
    if not stored:
        return {}
    try:
        value = json.loads(stored)
    except ValueError:
        return None
    return value if isinstance(value, dict) and value.get(FROM_BRIEF) is True else None


def brief_summary(stored: str, done: Sequence[str], dropped: Sequence[str]) -> str:
    """The stored summary once a session brief saved under the run adds its `done` and
    `dropped` items to `stored`, the run's: the done items joined with "; " after the
    earlier saves' and the dropped items after theirs, each cut to the summary's bounds.
    '' when `stored` is a summary briefs did not write, or when the save changes nothing."""
    prior = _brief_written(stored)
    if prior is None:
        return ""
    old_dropped = [str(d) for d in prior.get("dropped") or []]
    merged = summary_json(
        {
            "done": "; ".join(d for d in (str(prior.get("done") or ""), *done) if d)[:DONE_CHARS],
            "dropped": list(
                dict.fromkeys(d[:DROPPED_CHARS] for d in (*old_dropped, *dropped) if d)
            )[:DROPPED_ITEMS],
        },
        from_brief=True,
    )
    return "" if merged == stored else merged
