"""What an importer reads from a `memory.set` answer about review: whether the write
is stored as a proposal, and the lines that name the keys that wait for one."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from server.cli._client import option, printed_command

# Waiting keys named one to a line; the rest are counted.
KEYS_NAMED = 20


def stored_as_proposal(answer: object) -> bool:
    """Whether a `memory.set` answer says the write is stored as a proposal: its `status`
    is `proposed`, or an advisory begins `review_required:`, which is all a dry run
    answers. False for anything else, an answer that is no mapping included."""
    if not isinstance(answer, Mapping):
        return False
    if answer.get("status") == "proposed":
        return True
    advisories = answer.get("advisories")
    return isinstance(advisories, list | tuple) and any(
        isinstance(a, str) and a.startswith("review_required:") for a in advisories
    )


def waiting_lines(keys: Sequence[str], namespace: str, session: Sequence[str] = ()) -> list[str]:
    """The lines an importer prints for the writes stored as proposals, [] for none: a
    header with the command that lists them, the first `KEYS_NAMED` keys in write order
    and a count of the rest. `session` is the `--org`, `--server` and `--profile` that
    command carries, as `loom proposals` takes them. A character of a key that is not
    printable prints as a space, so a stored key cannot start a line or move the cursor."""
    if not keys:
        return []
    words = ["loom", "proposals", "list", *option("--namespace", namespace)]
    listing = f"({printed_command(words, session)})"
    if len(keys) == 1:
        header = "1 write is stored as a proposal and is served after an admin accepts it"
    else:
        header = (
            f"{len(keys)} writes are stored as proposals and are served after an admin accepts them"
        )
    lines = [f"{header} {listing}:"]
    for key in keys[:KEYS_NAMED]:
        lines.append("  " + "".join(c if c.isprintable() else " " for c in key))
    if len(keys) > KEYS_NAMED:
        lines.append(f"  and {len(keys) - KEYS_NAMED} more")
    return lines
