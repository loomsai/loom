"""What a decision mark's note, its hit line, its history line and a `decisions` warning
say, as a reader of each decision is told them: the scenario and the kind of a change
only to a reader of the decision, a successor's key only to a reader of the successor,
and one fix per mark, by where the document's text is changed."""

from __future__ import annotations

import json
from typing import Any

from server.knowledge.app.decision_mark_reads import DecisionPage
from server.knowledge.domain import mark_notes
from server.knowledge.domain.decision_links import split_address
from server.knowledge.domain.document_links import LinkWarning
from server.knowledge.domain.mark_notes import (
    UNREAD_DECISION,
    UNREADABLE_DECISION,
    UNREADABLE_SCENARIO,
    ServedClose,
    ServedDecision,
)
from server.knowledge.domain.text_owner import LOOM_OWNER, TextOwner
from server.memory.app.decision_targets import ReaderView
from tests.unit._served_marks import (
    D2,
    DECIDED_ON,
    S2_OUTCOME,
    S2_SCENARIO,
    SCENARIO,
    D,
    changed,
    decision_change,
    decision_mark,
    part,
    stored_decision_mark,
    superseded,
)

REPO = TextOwner(kind="repository", repo="r1", repo_name="acme/shop", repo_path="specs/upload.md")
SOURCE = TextOwner(kind="source", source_name="Confluence")


def note(*decisions: ServedDecision, owner: TextOwner = LOOM_OWNER) -> str:
    return mark_notes.decision_note(
        decisions, owner, mark_notes.write_mode(owner), draft_clears=False
    )


SWAP = f"replace {D} with {D2}"
LOOM_FIX = f"fix it with knowledge.upsert: in the decisions: list of its frontmatter text, {SWAP}"


def test_superseded_note_matches_the_prd_text() -> None:
    assert note(superseded()) == (
        f'Decision superseded: this document rests on "{SCENARIO}" ({D}), superseded on '
        f'2026-12-14 by "{S2_SCENARIO}" ({D2}), which decided: "{S2_OUTCOME}"; check that '
        f"this document matches it before relying on it; {LOOM_FIX}"
    )


def test_the_hit_note_and_the_mark_note_carry_it() -> None:
    m = decision_mark(superseded())
    text = note(superseded())
    hit = mark_notes.hit_note([m], [], owner=LOOM_OWNER, mode="publish", draft_clears=False)
    assert hit == f" ({text})"
    assert mark_notes.mark_note(m, None, owner=LOOM_OWNER, mode="publish", draft_clears=False) == (
        text
    )
    assert mark_notes.cannot_check_note(m) == ""


def test_fix_by_owner_kind() -> None:
    """The three PRD fix forms: knowledge.upsert for a document written in Loom, the file
    and commit for a repository's document (keys bare in its own namespace), the source
    for a synced one."""
    assert note(superseded()).endswith(f"; {LOOM_FIX}")
    bare = superseded(printed="decision:3f9a0c2e7b1d4a55", successor_printed=D2.split("/")[1])
    assert note(bare, owner=REPO).endswith(
        "; fix specs/upload.md in acme/shop: in decisions:, replace decision:3f9a0c2e7b1d4a55 "
        "with decision:77c2d1e09a4b6f18, and commit"
    )
    assert note(superseded(), owner=SOURCE).endswith(
        f"; fix it in Confluence: in decisions:, {SWAP}"
    )


def test_a_departed_decision_is_deleted_and_a_kept_key_is_confirmed() -> None:
    withdrawn = note(changed("retired"))
    assert withdrawn == (
        f'Decision withdrawn: "{SCENARIO}" ({D}) was withdrawn on 2026-12-14; fix it with '
        f"knowledge.upsert: delete {D} from the decisions: list of its frontmatter text"
    )
    assert note(changed("expired")) == (
        f'Decision expired: "{SCENARIO}" ({D}) was valid until 2026-12-14; fix it with '
        f"knowledge.upsert: delete {D} from the decisions: list of its frontmatter text"
    )
    revised = note(changed("revised", outcome="Retry each part after 5 s."))
    assert revised == (
        f'Decision revised: "{SCENARIO}" ({D}) was revised on 2026-12-14; it now decides: '
        '"Retry each part after 5 s."; compare it with what this document says; fix it with '
        "knowledge.upsert, then confirm it is still accurate"
    )
    assert note(changed("revised"), owner=REPO).endswith(
        "; fix specs/upload.md in acme/shop and commit, then confirm it is still accurate"
    )


def test_four_superseded_parts_name_two_then_more_and_one_fix() -> None:
    """AC16: four decisions superseded together are named two by their lead sentence, the
    rest counted, with one fix swapping all four."""
    keys = [f"code-shop/decision:{c * 16}" for c in "abcd"]
    later = [f"code-shop/decision:{c * 16}" for c in "efgh"]
    parts = [
        superseded(k, s, successor_outcome="")
        for k, s in zip(reversed(keys), reversed(later), strict=True)
    ]
    text = note(*parts)
    lead = 'Decision superseded: this document rests on "{s}" ({k}), superseded on 2026-12-14 by "{s2}" ({k2})'
    first = lead.format(s=SCENARIO, k=keys[0], s2=S2_SCENARIO, k2=later[0])
    second = lead.format(s=SCENARIO, k=keys[1], s2=S2_SCENARIO, k2=later[1])
    swaps = ", ".join(f"replace {k} with {s}" for k, s in zip(keys, later, strict=True))
    assert text == (
        f"{first}. {second}; +2 more decisions changed; check this document against them "
        "before relying on it; fix it with knowledge.upsert: in the decisions: list of its "
        f"frontmatter text, {swaps}"
    )


def test_successor_unreadable_names_no_key() -> None:
    """AC3: a successor its reader cannot read is `a decision you cannot read`, its key is
    printed nowhere, and the fix asks someone who can read it."""
    d = superseded(
        successor="",
        successor_printed="",
        successor_readable=False,
        successor_scenario=UNREADABLE_SCENARIO,
        successor_outcome="",
    )
    text = note(d)
    assert text == (
        f'Decision superseded: this document rests on "{SCENARIO}" ({D}), superseded on '
        "2026-12-14 by a decision you cannot read; check that this document matches it before "
        "relying on it; ask someone who can read the decision that superseded it, or delete "
        f"{D} from the decisions: list of its frontmatter text"
    )
    assert "77c2d1e09a4b6f18" not in text and S2_SCENARIO not in text


def test_every_part_unreadable_gives_the_generic_line() -> None:
    """AC3: a reader of no decision gets the generic line, names no key, and is told who
    can check; with a decision it reads, the note words that one and counts the other."""
    m = decision_mark(UNREADABLE_DECISION, UNREADABLE_DECISION)
    hit = mark_notes.hit_note([m], [], owner=LOOM_OWNER, mode="publish", draft_clears=False)
    assert hit == mark_notes.TEMPLATES["hit.decision_unreadable"]
    assert mark_notes.cannot_check_note(m) == mark_notes.TEMPLATES["cannot_check.decision"]
    assert mark_notes.synth_stale_line(m) == mark_notes.TEMPLATES["synth_stale_decision"]
    assert "decision:" not in hit
    mixed = note(superseded(), UNREADABLE_DECISION)
    assert "; +1 more decisions changed; check this document against them" in mixed
    # the fix is for the part its reader can read: an unreadable part asks no confirm of it
    assert mixed.endswith(f"; {LOOM_FIX}")


def test_an_unread_decision_says_to_try_again() -> None:
    """A failed read is served unread: never as a decision its reader may not read, which
    would send them to a steward."""
    m = decision_mark(UNREAD_DECISION)
    hit = mark_notes.hit_note([m], [], owner=LOOM_OWNER, mode="publish", draft_clears=False)
    assert hit == mark_notes.TEMPLATES["hit.decision_unread"]
    assert mark_notes.cannot_check_note(m) == mark_notes.TEMPLATES["cannot_check.decision_unread"]
    both = decision_mark(UNREAD_DECISION, UNREADABLE_DECISION)
    assert mark_notes.cannot_check_note(both) == mark_notes.TEMPLATES["cannot_check.decision"]


def test_outcome_worked_and_failed_and_unknown() -> None:
    worked = note(changed("outcome_recorded", worked=True))
    assert worked == (
        f'Decision outcome recorded: "{SCENARIO}" ({D}) was recorded as working on '
        "2026-12-14. If this document says the result is not known yet, update it; otherwise "
        "confirm it is still accurate."
    )
    failed = note(changed("outcome_recorded", worked=False))
    assert failed == (
        f'Decision outcome recorded: "{SCENARIO}" ({D}) was recorded as not working on '
        "2026-12-14; check whether this document still recommends it; fix it with "
        "knowledge.upsert, then confirm it is still accurate"
    )
    unknown = note(changed("outcome_recorded", realized_outcome="Retries fell by half."))
    assert unknown == (
        f'Decision outcome recorded: "{SCENARIO}" ({D}) had its outcome recorded on '
        '2026-12-14: "Retries fell by half."; compare it with what this document says; fix it '
        "with knowledge.upsert, then confirm it is still accurate"
    )


def test_a_change_kind_this_build_does_not_know_is_worded_for_its_reader() -> None:
    """A readable part whose stored change kind a later build wrote (served with none) is
    worded as a change to check, never as a decision its reader cannot read."""
    text = note(changed(""))
    assert text == (
        f'Decision changed: "{SCENARIO}" ({D}) changed on 2026-12-14; compare it with what '
        "this document says; fix it with knowledge.upsert, then confirm it is still accurate"
    )
    m = decision_mark(changed(""))
    hit = mark_notes.hit_note([m], [], owner=LOOM_OWNER, mode="publish", draft_clears=False)
    assert hit == f" ({text})" and mark_notes.cannot_check_note(m) == ""


def test_the_synthesis_line_leads_with_the_first_readable_change() -> None:
    m = decision_mark(UNREADABLE_DECISION, changed("retired"))
    assert mark_notes.synth_stale_line(m) == (
        f'[Loom: this document may be stale: Decision withdrawn: "{SCENARIO}" ({D}) was '
        "withdrawn on 2026-12-14]"
    )


def test_a_draft_that_clears_the_mark_is_the_fix() -> None:
    text = mark_notes.decision_note([superseded()], LOOM_OWNER, "publish", draft_clears=True)
    assert text.endswith(f"; {mark_notes.LEAVE_DRAFT}")


def _closed(how: str, d: ServedDecision | None) -> Any:
    close = ServedClose(
        at=DECIDED_ON,
        how=how,
        by="",
        by_kind="",
        by_channel="",
        note="",
        revision=0,
        commit="",
        commit_author="",
    )
    return part(kind="decision", open=False, closed=close, decision=d)


def test_history_lines() -> None:
    gone = mark_notes.decision_close_line(_closed("decision_gone", UNREADABLE_DECISION))
    assert gone == "Decision removed: it was erased or removed for privacy; the part closed."
    back = mark_notes.decision_close_line(_closed("decision_returned", changed("revised")))
    assert back == (
        f'Decision back: "{SCENARIO}" is again as this document last saw it; the part closed.'
    )
    unread = mark_notes.decision_close_line(_closed("decision_returned", UNREADABLE_DECISION))
    assert unread == "Decision back as this document last saw it; the part closed."
    assert mark_notes.decision_close_line(_closed("confirmed", changed("revised"))) == ""


def _warn(code: Any, declared: str = D, detail: str = "", key: Any = "decisions") -> LinkWarning:
    return LinkWarning(code, key, declared, detail)


def _text(w: LinkWarning, **kw: Any) -> str:
    args: dict[str, Any] = {"doc_namespace": "team-arch", "loom_held": False, "view": None}
    return mark_notes.decision_warning_text(w, **(args | {"successor": None} | kw))


def test_warning_texts() -> None:
    bare = "decision:3f9a0c2e7b1d4a55"
    assert _text(_warn("unknown", bare), elsewhere=("code-shop",)) == (
        f"Stored; decisions: {bare} is not linked: it is not in team-arch, or you cannot read "
        f"it. Write code-shop/{bare}."
    )
    assert _text(_warn("unknown", bare)) == (
        f"Stored; decisions: {bare} is not linked: it is not in team-arch, or you cannot read "
        f"it. If it is in another namespace, write <namespace>/{bare}."
    )
    assert _text(_warn("unknown")) == (
        f"Stored; decisions: {D} is not linked: it is not in code-shop, or you cannot read it."
    )
    s2 = superseded(D2, "", scenario=S2_SCENARIO)
    assert _text(_warn("not_live", detail="superseded"), successor=s2) == (
        f'Stored; decisions: {D} is not linked: it was superseded by "{S2_SCENARIO}" before it '
        f"was named. Name {D2} instead."
    )
    assert _text(_warn("not_live", detail="superseded"), successor=UNREADABLE_DECISION) == (
        f'Stored; decisions: {D} is not linked: it was superseded by "{UNREADABLE_SCENARIO}" '
        "before it was named."
    )
    assert _text(_warn("not_live", detail="retired")) == (
        f"Stored; decisions: {D} is not linked: it was withdrawn before it was named."
    )
    assert _text(_warn("not_live", detail="expired")) == (
        f"Stored; decisions: {D} is not linked: it expired before it was named."
    )
    assert _text(_warn("not_a_key", "ADR-12")) == (
        "Stored; decisions: ADR-12 is not linked: it is not a decision key. Write "
        "decision:<16 hex>, <namespace>/decision:<16 hex> or memory:<namespace>/decision:<16 hex>."
    )
    assert _text(_warn("not_linked_yet")) == (
        f"Stored; decisions: {D} is not linked yet: links start when the server upgrade finishes."
    )
    assert _text(_warn("own_namespace_only")) == (
        f"Stored; decisions: {D} is not linked: a repository or synced document links only "
        "decisions in team-arch."
    )
    assert _text(_warn("limit_exceeded", "", "23")) == (
        "Stored; decisions: names 23 keys; only the first 20 are linked."
    )
    assert _text(_warn("decision_key_in_supersedes", bare, "supersedes", "supersedes")) == (
        f"Stored; supersedes: {bare} is a decision key, and supersedes: names documents. Name "
        "it under decisions:, or supersede it with decision.record supersedes."
    )


def test_still_names_changed_warnings() -> None:
    """N2.7: the three kinds, the Loom-held suffix, and a writer who cannot read D, who is
    told no kind or date."""
    still = _warn("still_names_changed", detail="superseded")
    prd = (
        f"Stored; decisions: {D} stays linked: the decisions: list in this document's "
        f"frontmatter text still names it, and it was superseded on 2026-12-14 by {D2}. The "
        "document stays possibly stale until that list names the new key in its place or the "
        "document is confirmed."
    )
    assert _text(still, view=superseded()) == prd
    assert _text(still, view=superseded(), loom_held=True) == (
        prd + " The decisions argument only adds keys."
    )
    withdrawn = _text(_warn("still_names_changed", detail="retired"), view=changed("retired"))
    assert withdrawn == (
        f"Stored; decisions: {D} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and it was withdrawn on 2026-12-14. The document "
        "stays possibly stale until the key is deleted from that list or the document is "
        "confirmed."
    )
    expired = _text(_warn("still_names_changed", detail="expired"), view=changed("expired"))
    assert ", and it expired on 2026-12-14. The document stays possibly stale until the key" in (
        expired
    )
    hidden = _text(still, view=UNREADABLE_DECISION)
    assert hidden == (
        f"Stored; decisions: {D} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and a decision this document rests on changed; ask "
        "someone who can read it."
    )
    assert "superseded" not in hidden and "2026" not in hidden


def test_no_note_of_an_unreadable_part_names_its_key_or_kind() -> None:
    """N2.6, in every text a mark serves: no key, no scenario, no kind."""
    m = decision_mark(UNREADABLE_DECISION)
    texts = [
        mark_notes.hit_note([m], [], owner=LOOM_OWNER, mode="publish", draft_clears=False),
        mark_notes.mark_note(m, None, owner=LOOM_OWNER, mode="publish", draft_clears=False),
        mark_notes.cannot_check_note(m),
        mark_notes.synth_stale_line(m),
    ]
    joined = json.dumps(texts)
    for secret in ("decision:", SCENARIO, "superseded", "revised", "withdrawn", "expired"):
        assert secret not in joined, secret


def test_a_superseded_part_with_no_successor_is_deleted() -> None:
    """A successor that is no decision key names none: the key is deleted, not swapped."""
    none = changed("superseded")
    assert note(none) == (
        f'Decision superseded: this document rests on "{SCENARIO}" ({D}), superseded on '
        "2026-12-14; check that this document matches it before relying on it; fix it with "
        f"knowledge.upsert: delete {D} from the decisions: list of its frontmatter text"
    )


def test_a_revision_beside_a_supersession_swaps_once_and_confirms_once() -> None:
    other = "code-shop/decision:" + "c" * 16
    text = note(superseded(), changed("revised", printed=other))
    assert text.endswith(f"; {LOOM_FIX}, then confirm it is still accurate")
    assert text.count("confirm it is still accurate") == 1


def test_a_decision_with_no_record_is_named_by_its_key() -> None:
    """A decision row whose record was never written reads readable with no text
    (`ReaderView(True)`): a lead names it, and such a successor, by key alone, never as
    `""`."""
    (sup,) = stored_decision_mark().parts
    textless = {split_address(D): ReaderView(True), split_address(D2): ReaderView(True)}
    assert note(DecisionPage(textless).served(sup, "team-arch")) == (
        f"Decision superseded: this document rests on ({D}), superseded on 2026-12-14 by "
        f"({D2}); check that this document matches it before relying on it; {LOOM_FIX}"
    )
    readable_successor = textless | {split_address(D2): ReaderView(True, scenario=S2_SCENARIO)}
    assert note(DecisionPage(readable_successor).served(sup, "team-arch")).startswith(
        f'Decision superseded: this document rests on ({D}), superseded on 2026-12-14 by "'
        f'{S2_SCENARIO}" ({D2})'
    )
    leads = {
        "revised": f"Decision revised: ({D}) was revised on 2026-12-14;",
        "retired": f"Decision withdrawn: ({D}) was withdrawn on 2026-12-14;",
        "expired": f"Decision expired: ({D}) was valid until 2026-12-14;",
        "outcome_recorded": f"Decision outcome recorded: ({D}) was recorded as working on",
    }
    for kind, lead in leads.items():
        change = decision_change(change_kind=kind, successor="", worked=True)
        (p,) = stored_decision_mark(change).parts
        text = note(DecisionPage(textless).served(p, "team-arch"))
        assert text.startswith(lead) and '""' not in text, text


def test_decision_fix_redraft() -> None:
    """A redraft lists the decisions as they are now: it is the fix in place of the key
    edits, and a confirm follows for a part whose key stays right."""
    command = "loom docs from-code src/pkg --repo code-shop"
    owner = TextOwner(kind="loom", redraft=command)

    def fix(*parts: ServedDecision, mode: Any = "publish") -> str:
        return mark_notes.decision_fix(parts, owner, mode, draft_clears=False)

    assert fix(superseded()) == fix(changed("retired")) == f"redraft it with `{command}`"
    confirm = f"redraft it with `{command}`; publish it, then confirm it is still accurate"
    assert fix(changed("revised")) == fix(changed("outcome_recorded")) == confirm
    assert fix(superseded(), changed("revised")) == confirm
    assert fix(changed("revised"), mode="draft") == confirm
    # The code drafter's write is refused on a protected document: it keeps its clause.
    assert "redraft" not in fix(superseded(), mode="protected")
    assert note(changed("revised"), owner=owner).endswith(f"; {confirm}")
