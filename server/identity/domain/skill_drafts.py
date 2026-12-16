"""The rules of a skill save that read what the namespace already holds.

`skill.save` checks the folder (`skill_format`), then asks these rules, under the
namespace's lease, whether the save may write: the compare-and-set on the latest
revision, the namespace's bounds, and what a service account may not replace. Every
answer reads the fold (`skill_state.fold`), never a row by a rule of its own. Pure, no
I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from server.identity.domain.skill_state import DRAFT, REJECTED, Row, SkillState
from server.memory.domain.trust import PROCESS_PREFIX

SKILLS_MAX = 200  # not a setting: the per-namespace bound a save's refusal names
SAVES_MAX = 500  # not a setting: the per-skill bound a save's refusal names
SERVICE_DRAFTS_MAX = 20  # not a setting: the per-namespace bound a save's refusal names
NOTE_CHARS_MAX = 500  # not a setting: a note accepted by one build is read by every other
SOURCE_CHARS_MAX = 512  # not a setting: a source accepted by one build is read by every other


@dataclass(frozen=True)
class Refusal:
    """A save the namespace refuses: the rule's code and a message that names the bound."""

    code: str
    message: str


def by_skill(rows: Iterable[Row]) -> dict[tuple[str, str], list[Row]]:
    """The rows of each skill, keyed by its namespace and name, in the order given."""
    grouped: dict[tuple[str, str], list[Row]] = {}
    for row in rows:
        grouped.setdefault((str(row["namespace"]), str(row["name"])), []).append(row)
    return grouped


def saved_by_service_account(row: Row) -> bool:
    """Whether a service account's token saved the row: its actor is a process. The
    token's claim is the only signal the server has, so a person's token minted as a
    service account counts as one."""
    return str(row["actor"]).startswith(PROCESS_PREFIX)


def saved_by_person(row: Row) -> bool:
    """Whether a signed-in person saved the row. A row with no actor (sign-in off) names
    nobody a service account could displace."""
    return bool(row["actor"]) and not saved_by_service_account(row)


def bound_refusal(
    name: str, states: Mapping[str, SkillState], *, service_account: bool
) -> Refusal | None:
    """The bound a save of `name` would break, None when it may write. `states` is the
    fold of each skill the namespace's rows name. A deleted revision counts under no
    bound from its `delete` row on, whether or not its rows have left the table."""
    state = states.get(name)
    exists = state is not None and state.latest_revision > 0
    if not exists and sum(1 for s in states.values() if s.latest_revision) >= SKILLS_MAX:
        return Refusal(
            "skills_max",
            f"the namespace holds {SKILLS_MAX} skills, the most it may; delete one with "
            "`skill.delete` to save another",
        )
    if state is not None and len(state.revisions) >= SAVES_MAX:
        return Refusal(
            "revisions_max",
            f"the skill holds {SAVES_MAX} saved revisions, the most it may; delete "
            "revisions with `skill.delete` to save another",
        )
    if not service_account:
        return None
    if state is not None and state.open_draft:
        if saved_by_person(state.revisions[state.open_draft].row):
            return Refusal(
                "person_draft_open",
                "a person saved the open draft of this skill; a service account does "
                "not replace it",
            )
    drafts = sum(
        1
        for s in states.values()
        if s.open_draft and saved_by_service_account(s.revisions[s.open_draft].row)
    )
    if drafts >= SERVICE_DRAFTS_MAX:
        return Refusal(
            "service_drafts_max",
            f"the namespace holds {SERVICE_DRAFTS_MAX} open drafts saved by service "
            "accounts, the most it may",
        )
    return None


def contributors(savers: Iterable[str], state: SkillState, replaced: Sequence[str]) -> list[str]:
    """Who a reviewer of the new revision may not be: its savers (the token's subject
    and the principal that created the token), after `replaced`, the contributors of
    the revision it replaces, when that revision's text was never published. A
    published revision was reviewed, so a draft saved over it carries its savers alone."""
    latest = state.revisions.get(state.latest_revision)
    carried = replaced if latest is not None and latest.state in (DRAFT, REJECTED) else ()
    return list(dict.fromkeys(name for name in (*carried, *savers) if name))
