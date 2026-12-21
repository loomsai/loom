"""What an import leaves out of a session the coding-agent plugin recorded: the turns a
person kept off the record, or the whole session when its off-the-record state cannot be
read or does not match the run ledger."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from server.cli._transcript_exports import ExportTurn
from server.cli._transcripts import checkout_root
from server.cli.client_state import (
    SKILL_BODY_MARKER,
    SessionRecord,
    Unreadable,
    off_at,
    offhold_path,
    rest_key,
    session_record,
    switch_word,
    turn_ms,
)
from server.cli.doctor_client import intended_namespace
from server.core.listed_names import quoted_name
from server.core.naming import NAMESPACE_MAX_LEN, slugify

UNREADABLE_RECORD = "its off-the-record record under ~/.loom/state cannot be read ({reason})"
NOT_DURABLE = "Loom could not record its off-the-record span durably"
LEDGER_ONLY = "the run ledger marks it off the record and this machine holds no span record for it"
LEDGER_UNREADABLE = (
    "the run ledger of namespace {namespace} could not be read to check for off-the-record marks"
)
LEDGER_UNNAMED = (
    "the plugin names its run ledger after the session's project folder, which the session "
    "does not record, so its off-the-record marks could not be checked"
)
# The plugin's CLOSE_SKEW_MS: how far a switch turn's time and the span edge its prompt
# hook wrote may lie apart.
_CLOSE_SKEW_MS: Final = 120_000  # not a setting: the plugin's constant, which this mirrors


@dataclass(frozen=True)
class LedgerMark:
    off: bool  # some run of the session carries the plugin's off mark
    spans: int  # the most off spans a run counts


@dataclass(frozen=True)
class LedgerUnread:
    namespace: str  # whose run ledger could not be read; "" when it could not be named


# A session's off mark across the ledgers an import reads, or the one it could not read.
LedgerRead = Callable[[str], LedgerMark | LedgerUnread]


def unread_reason(unread: LedgerUnread) -> str:
    if not unread.namespace:
        return LEDGER_UNNAMED
    return LEDGER_UNREADABLE.format(namespace=quoted_name(unread.namespace))


@dataclass(frozen=True)
class OffView:
    skip_reason: str = ""  # non-empty: skip the session whole
    record: SessionRecord | None = None  # the spans to filter turns by
    ledger_checked: bool = True


def off_view(
    session_id: str,
    *,
    home: Path,
    tmp: Path,
    ledger: LedgerRead | None,
) -> OffView:
    """How to import one plugin session: whole, by its spans, or not at all. `ledger`
    None (no token) checks the local record only; a ledger it could not read skips the
    session, naming that ledger's namespace."""
    rec = session_record(session_id, home=home)
    if isinstance(rec, Unreadable):
        return OffView(skip_reason=UNREADABLE_RECORD.format(reason=rec.reason))
    record = rec if isinstance(rec, SessionRecord) else None
    if os.path.lexists(offhold_path(session_id, tmp=tmp)):
        return OffView(skip_reason=NOT_DURABLE)
    if ledger is None:
        return OffView(record=record, ledger_checked=False)
    mark = ledger(session_id)
    if isinstance(mark, LedgerUnread):
        return OffView(skip_reason=unread_reason(mark))
    if mark.off and (record is None or not record.ever_off or mark.spans > len(record.spans)):
        return OffView(skip_reason=LEDGER_ONLY)
    return OffView(record=record)


def _line_recorded(record: SessionRecord | None, ms: int | None) -> bool:
    """Whether a span accounts for an `off-record` line at `ms` (the plugin's
    `lineRecorded`): one covers it, or starts up to _CLOSE_SKEW_MS after it. A line with no
    time is accounted for by none."""
    if record is None or ms is None:
        return False
    return off_at(record, ms) or any(0 <= s - ms <= _CLOSE_SKEW_MS for s, _ in record.spans)


def _closing_turns(
    turns: Sequence[ExportTurn],
    ms: Sequence[int | None],
    switches: Sequence[tuple[str, str] | None],
    record: SessionRecord,
) -> set[int]:
    """The `on-record` turns whose own prompt hook ended a span (the plugin's
    `closingTurns`): the host stamps such a turn a moment before the end its hook wrote,
    and the text after the switch was typed on the record. Only the nearest switch turn
    before the first turn after the end can be one, and only with the rest key its hook
    stored with the end."""
    out: set[int] = set()
    for _, end in record.spans:
        if end is None or off_at(record, end):
            continue
        want = next((key for e, key in record.closes if e == end), "")
        after = next((i for i, m in enumerate(ms) if m is not None and m > end), -1)
        if not want or after < 0:
            continue
        for i in range(after, -1, -1):
            sw = switches[i]
            if turns[i].role != "user" or (
                sw is None and SKILL_BODY_MARKER not in turns[i].content
            ):
                continue
            m = ms[i]
            if (
                sw is not None
                and sw[0] == "on-record"
                and m is not None
                and 0 <= end - m <= _CLOSE_SKEW_MS
                and rest_key(sw[1]) == want
            ):
                out.add(i)
            break
    return out


def kept_turns(
    turns: list[ExportTurn], view: OffView, switch_texts: Sequence[str]
) -> tuple[list[ExportTurn], int]:
    """The turns to send and how many were off the record (the plugin's `keptTurns`). A user
    turn whose first line is a switch, or a line the plugin refuses, loses that line, and an
    `off-record` line is dropped whole, as is the loom-switch skill's body; a turn inside a
    recorded span is off, except the text typed after the `on-record` that ended it. An
    `off-record` line no span accounts for (its prompt hook did not run) keeps what follows
    off until an `on-record` line; one a span accounts for is off as far as the span
    reaches, since the bare `on-record` that ended it may leave no turn. `switch_texts`, one
    per turn, is the text a switch is read from, and a switch turn keeps the rest of it."""
    record = view.record
    ms = [turn_ms(t.ts) for t in turns]
    switches = [
        switch_word(text) if t.role == "user" else None
        for t, text in zip(turns, switch_texts, strict=True)
    ]
    closers = _closing_turns(turns, ms, switches, record) if record else set()
    kept: list[ExportTurn] = []
    off = 0
    line_off = False
    for i, t in enumerate(turns):
        content = t.content
        sw = switches[i]
        if sw is not None:
            kind, content = sw
            if kind == "off-record":
                line_off = line_off or not _line_recorded(record, ms[i])
                off += 1
                continue
            if kind == "on-record":
                line_off = False
            if not content.strip():
                continue
        elif t.role == "user" and SKILL_BODY_MARKER in content:
            continue
        if i not in closers and (line_off or (record is not None and off_at(record, ms[i]))):
            off += 1
            continue
        kept.append(t if content == t.content else ExportTurn(t.role, content, t.msg_id, t.ts))
    return kept, off


@dataclass(frozen=True)
class LedgerScope:
    """The run ledgers an import reads, resolved once per command: its target, then the
    namespace the plugin hooks record to when it differs (`scopeFor` in the plugin's
    loom-client.mjs). `plugin` is "" when the plugin names that namespace after each
    session's project folder (`LOOM_PROJECT_SCOPE=namespace` without `LOOM_PROJECT_NAME`),
    as a namespace name takes it (`project_namespace`)."""

    target: str
    plugin: str

    def plugin_for(self, project: str) -> str:
        """The namespace the plugin hooks record to from `project`; "" when the plugin
        names it after a project that is not known."""
        if self.plugin or not project:
            return self.plugin
        return project_namespace(checkout_root(Path(project)).name)

    def namespaces(self, project: str) -> tuple[str, ...] | None:
        """The ledgers of a session of `project`. None: the plugin names its namespace
        after a project this session does not record. A namespace named after the
        folder also reads the folder's name as given, where an older plugin recorded."""
        plugin = self.plugin_for(project)
        if not plugin:
            return None
        names = [self.target, plugin]
        if not self.plugin:
            names.append(checkout_root(Path(project)).name)
        return tuple(dict.fromkeys(names))


def project_namespace(folder: str) -> str:
    """The namespace the plugin's LOOM_PROJECT_SCOPE=namespace mode writes to from a
    project folder's name (`projectNamespace` in the plugin's loom-client.mjs): its slug,
    else `p-` and 10 hex digits of its sha256, so two names with no ASCII letter or digit
    do not share one namespace."""
    slug = slugify(folder, max_len=NAMESPACE_MAX_LEN)
    return slug or "p-" + hashlib.sha256(folder.encode()).hexdigest()[:10]


def ledger_scope(
    target: str, *, home: Path, env: Mapping[str, str], claims: Mapping[str, Any]
) -> LedgerScope:
    if env.get("LOOM_PROJECT_SCOPE", "").strip() == "namespace":
        return LedgerScope(target, env.get("LOOM_PROJECT_NAME", "").strip())
    # LOOM_NAMESPACE, ~/.loom/config.json `namespace`, the token's `saves_to` claim,
    # its first concrete namespace claim, else "coding": never "".
    return LedgerScope(target, intended_namespace(home, dict(env), dict(claims)))
