"""The `SKILL.md` a draft built from memories holds, and why a memory is left out.

`render` is the whole template: the frontmatter, then one section a memory under its
key. No model writes or edits the text. `refusal` names the three reasons a memory
fills no draft; a memory that does not exist and one the caller cannot read give the
same code and the same message.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import yaml

NOT_FOUND = "memory_not_found"
SENSITIVITY_HIGH = "memory_sensitivity_high"
FILED_UNDER_USER = "memory_filed_under_user"

_MESSAGES = {
    NOT_FOUND: "no memory {pair} that this token reads",
    SENSITIVITY_HIGH: "{pair} is labelled high: a skill draft does not copy it",
    FILED_UNDER_USER: (
        "{pair} is filed under a user: a skill's text is erased with its namespace only, "
        "so that user's erasure would not reach a copy"
    ),
}


def refusal(*, sensitivity: str, user_id: str) -> str:
    """The code that refuses a row with this label and this user; "" for a row a draft
    may copy. A skill's rows have no user axis, so a copy of a row filed under a user
    would outlive that user's erasure."""
    if sensitivity == "high":
        return SENSITIVITY_HIGH
    if user_id not in ("", "-"):
        return FILED_UNDER_USER
    return ""


def message(code: str, namespace: str, key: str) -> str:
    """The refusal in words. It names the memory as the caller sent it."""
    return _MESSAGES[code].format(pair=f"{namespace}/{key}")


def _quoted_line(key: str, value: str) -> str:
    # A JSON string is a YAML double-quoted scalar, so a colon or a `#` in it loads.
    return f"{key}: {json.dumps(value, ensure_ascii=False)}" if value else f"{key}:"


def _name_line(name: str) -> str:
    """`name` unquoted, as a skill's frontmatter writes it, when YAML reads that line as
    the same string; quoted otherwise. Unquoted, `yes` loads as a flag and `1` as a
    number, text after ` #` is a comment, and a line feed starts another key."""
    plain = f"name: {name}"
    try:
        loads_as_given = yaml.safe_load(plain) == {"name": name}
    except Exception:  # noqa: BLE001 — a name YAML cannot load as given is written quoted, whatever the parser raises
        loads_as_given = False
    return plain if loads_as_given else _quoted_line("name", name)


def _section(key: str, value: Any) -> str:
    if isinstance(value, str):
        body = value.rstrip()
    else:
        body = "```json\n" + json.dumps(value, indent=2, ensure_ascii=False) + "\n```"
    return f"## {key}\n\n{body}" if body else f"## {key}"


def render(name: str, description: str, memories: Sequence[tuple[str, Any]]) -> str:
    """The `SKILL.md` built from `memories`, each a key and its value, in the order
    given.

    The frontmatter holds `name` (`_name_line`) and `description` as a JSON string; an
    empty one is the bare key. A string value is written as it is, without its trailing
    white space; any other value as a fenced JSON block, keys in their stored order.
    Sections are one empty line apart and the text ends with one line feed."""
    head = ["---", _name_line(name), _quoted_line("description", description), "---"]
    sections = [_section(key, value) for key, value in memories]
    return "\n\n".join(["\n".join(head), *sections]) + "\n"
