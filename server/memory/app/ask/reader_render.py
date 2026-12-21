"""Render search hits the way `memory.ask` reads them.

On a ten-conversation QA run the same ten hits scored 61.0 with a
plain "use only the memories below" prompt and 68.0 with the ask
synthesizer's prompt on the same model: date- and key-labelled excerpts,
evidence ordered by how the question reads it, and instructions to
enumerate sets and trust the most recent copy. An integrator reading
`memory.search` with its own prompt leaves those points on the table, so
`memory.search(render="reader")` returns this block and the instructions
next to the hits. Pure; no I/O."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from server.memory.domain import code_change, served_label
from server.memory.domain.check_flags import check_lines
from server.memory.domain.context_layout import (
    author_label,
    dispute_item_line,
    one_item,
    place_dispute_items,
    unshown_note,
    unshown_notes,
)

READER_EXCERPT_CHARS = 2000


def _get(h: Any, name: str) -> Any:
    if isinstance(h, dict):
        return h.get(name)
    return getattr(h, name, None)


def _date_of(h: Any) -> str:
    """The date a hit reflects: the event date first (`temporal_anchor`),
    then when it became true (`valid_at`), then when it was written."""
    for attr in ("temporal_anchor", "valid_at", "created_at"):
        v = _get(h, attr)
        if v:
            txt = str(v).replace("T", " ")
            if len(txt) >= 16 and txt[11:16] not in ("00:00", ""):
                return txt[:16]
            return txt[:10]
    return "undated"


# What an external reader must say when the memories do not support an
# answer. memory.ask never reaches its prompt on an unsupported question:
# the retrieval gate abstains first. A reader handed the block has no gate,
# and on a ten-conversation QA run the bare synthesizer prompt
# answered 55% of adversarial questions the bench template abstained on.
READER_ABSTAIN_TEXT = "Not enough information in memory to answer."


def reader_instructions() -> str:
    """The synthesizer's system prompt plus the abstention rule an external
    reader needs because it sits after no retrieval gate."""
    from server.memory.app.ask.prompts import _SYNTH_SYSTEM

    return (
        f"{_SYNTH_SYSTEM} If none of the memories supports an answer to the question, "
        f"or the question presumes something the memories contradict or never state, "
        f"reply exactly: {READER_ABSTAIN_TEXT}"
    )


def render_reader_block(
    hits: list[Any], question: str = "", *, label_namespace: str = "", namespace: str = ""
) -> str:
    """One paragraph per hit: `[date] [memory_key] (type) excerpt`, in the
    order `memory.ask` would read them for this question (chronological for
    temporal questions, rank order otherwise). A hit with use guidance names its next
    step after its key (`[use: <step>]`): the excerpt follows the type and the code note,
    and nothing but a restatement note follows the excerpt on its line, so a row served
    short ends with its cut mark (`cut_mark.marked`). A meeting decision's words no person
    checked follow on lines indented under it, one `Check …` line each
    (`check_flags.check_lines`). A hit from `label_namespace`
    names it beside its type: `(decision, code-acme)`. A hit that names code says
    before its excerpt which state its code is in, the commit its link was anchored
    at and the day it was written, and one whose code is now at another name or path
    says where (`code_change.hit_note`). A labelled hit (`served_label.line_label`: out of
    date, contradicted, refuted, set aside, upstream changed, undecided or scoped) carries
    its label before its served text (`served_label.text`), and no `[use: …]`: a step
    beside the label would be a second instruction on one line. An out-of-date or
    upstream-changed hit prints no code note, and an out-of-date one names the writer of a
    row the caller did not write after its type (`by=`, from its event's `writer`, set
    only on a server with sign-in). The block then opens with what was compared
    (`code_change.compared`) and the legend of the labels printed (`served_label.legend`).

    A definition whose guidance carries a dispute object is followed, inside its
    paragraph, by one indented item per other claim (`dispute_items`): data with its own
    writer, each on lines indented under it, so a blank line in a body starts no
    paragraph. A claim that is itself a hit of `namespace`, the namespace the search
    addressed, is printed once, in its own paragraph, whose text starts with the lead.
    A disputed definition whose dispute object is incomplete says so
    (`unshown_notes`): once for the definitions that share a key with it, at the end of
    the paragraph that holds the last of them printed, and after the read that lists
    every claim when no line named it yet."""
    if not hits:
        return ""
    from server.memory.app.ask.rendering import evidence_order

    # evidence_order reads attributes (it is written for hit models); a dict
    # hit from a transport or a test is wrapped so it orders the same way.
    objs = [SimpleNamespace(**h) if isinstance(h, dict) else h for h in hits]
    ordered, _mode = evidence_order(objs, None, question)
    keys = {str(_get(h, "memory_key") or "") for h in ordered}
    disputes = [
        (
            str(_get(h, "memory_key") or "")
            if (_get(h, "namespace") or namespace) == namespace
            else "",
            _get(_get(h, "use_guidance"), "definition_dispute"),
        )
        for h in ordered
    ]
    leads, under = place_dispute_items(disputes)
    parts = []
    labels = []
    writer_shown = False
    read_named = False
    for h, lead, claims, noted in zip(ordered, leads, under, unshown_notes(disputes), strict=True):
        key = str(_get(h, "memory_key") or "")
        raw_type = str(_get(h, "memory_type") or "")
        mtype = raw_type or "memory"
        if label_namespace and _get(h, "namespace") == label_namespace:
            mtype = f"{mtype}, {label_namespace}"
        stage = str(_get(h, "stage") or "")
        event = _get(h, "event")
        lbl = served_label.line_label(
            stage,
            str(_get(h, "said_by") or ""),
            event,
            not_current=served_label.not_current_of(h),
            contradicted_on=str(_get(h, "contradicted_by_user") or ""),
            upstream=_get(h, "upstream_change"),
            scope=str(_get(h, "fact_scope_label") or ""),
            unconfirmed=served_label.unconfirmed_of(h),
        )
        labels.append(lbl)
        writer = str(_get(event, "writer") or "") if event else ""
        writer_shown = writer_shown or bool(writer)
        excerpt = served_label.text(
            str(_get(h, "content_excerpt") or ""), stage, raw_type, json_text=True
        )
        text = excerpt[:READER_EXCERPT_CHARS]
        guidance = _get(h, "use_guidance")
        step = _get(guidance, "next_step") if guidance and not lbl else ""
        use = f" [use: {step}]" if step else ""
        # An event's or upstream label is the line's one parenthetical: no code note
        # beside it.
        quiet = event or lbl.startswith(served_label.UPSTREAM_MARK)
        code = "" if quiet else code_change.hit_note(h)
        by = author_label([writer]) if writer else ""
        text = served_label.lead(lbl) + (f"{lead} {text}" if lead else text)
        checks = "".join(f"\n  {c}" for c in check_lines(_get(h, "check_flags") or ()))
        items = ""
        for claim in claims:
            line = dispute_item_line(claim, body_chars=None, read=not read_named)
            # Each line of the item is indented under the paragraph's first.
            items += "\n  " + one_item(line).replace("\n", "\n  ")
            read_named = True
        note = ""
        if noted:
            note, read_named = unshown_note(read=not read_named), True
        parts.append(
            f"[{_date_of(h)}] [{key}]{use} ({mtype}){code}{by} {text}"
            f"{_restatement_note(h, keys)}{checks}{items}{note}"
        )
    compared = code_change.compared(str(_get(h, "code_state") or "") for h in ordered)
    legend = served_label.legend(labels, writer_shown=writer_shown)
    opening = [x for x in (compared, legend) if x]
    return "\n\n".join([*opening, *parts])


def _restatement_note(h: Any, keys_in_block: set[str]) -> str:
    """A chunk or digest the fusion capped under
    the fact it cites (`score_components.cites_fact`) is served with a note
    naming that fact as the current value. The cap orders the rows; the
    reader's own rule ("trust the most recent") would still read a later-dated
    transcript line "You live in Ujjain, saved as `where_i_live`" over the
    edited `where_i_live` row.
    The note is added only when the cited row is in the served block."""
    comps = _get(h, "score_components")
    cited = str(comps.get("cites_fact") or "") if isinstance(comps, dict) else ""
    if not cited or cited not in keys_in_block:
        return ""
    return (
        f" (restates [{cited}] as it stood when this was said;"
        f" the [{cited}] row carries the current value)"
    )
