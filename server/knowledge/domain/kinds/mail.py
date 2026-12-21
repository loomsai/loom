"""One mail thread as one document, for every mail engine: messages grouped into threads,
each thread composed as a head and then one block and one citable turn per message,
oldest first, without the history a message quotes or its signature. Pure: no I/O; the
thread bounds default to their settings at the call.

A thread is the upstream's conversation when it names one, else a chain of replies linked
by their reply headers, each sent within the thread window of the message it answers,
whichever of the two a sender's clock dated first. A forward starts a thread of its own.
Automated mail (auto-replies, delivery reports, mail from a no-reply address, and bulk
mail that nobody answered) is left out and counted unless the source includes it. A thread
past the message bound, or whose messages span more than the window, continues in a
further part that names the one before it.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import (
    DOCUMENT_MAX_BYTES,
    Participant,
    Turn,
    TurnMap,
    block_spans,
    fit_blocks,
    normalize_name,
)
from server.settings import settings

AutomatedSenders = Literal["exclude", "include"]
# The headers a message keeps, by lower-cased name: the ones that mark automated mail.
AUTOMATED_HEADERS: Final = ("auto-submitted", "precedence", "x-autoreply", "x-autorespond")
# Local parts of the addresses only machines send from.
AUTOMATED_LOCAL_PARTS: Final = frozenset(
    {"no-reply", "noreply", "do-not-reply", "donotreply", "mailer-daemon", "postmaster"}
)
MAX_QUOTE_SCAN: Final = 200_000  # not a setting: characters a quote strip reads per message
SIGNATURE_DELIMITER: Final = "-- "
NO_NEW_TEXT: Final = "(no new text)"
ENCRYPTED_TEXT: Final = "Body not stored: the message is encrypted."
OMITTED_TEXT: Final = "Body not stored: the sender is outside the organization."
# `precedence` values of bulk mail: automated while nobody answers in the thread. Not
# `list`, which a list manager stamps on every post it relays, a person's included.
_BULK: Final = frozenset({"bulk", "junk"})
_REPLY_PREFIX = r"re(?:\[\d+\])?\s*:\s*"
_REPLIED = re.compile(rf"^(?:{_REPLY_PREFIX})+", re.IGNORECASE)
# A forward's subject, after any reply prefixes.
_FORWARD = re.compile(rf"\s*(?:{_REPLY_PREFIX})*fwd?\s*:", re.IGNORECASE)
# A reply header as a client writes it above the history it quotes, read on one line.
_REPLY_HEADER = re.compile(r"On .{1,200} wrote:")
_SEPARATOR = re.compile(
    r"-{2,}\s*(?:original|forwarded) message\s*-{2,}|begin forwarded message:", re.IGNORECASE
)
# A rule line: what a client writes above a copy, and a list or a gateway above its footer.
_RULE = re.compile(r"[-_]{5,}")
# The lines a client writes above an unmarked copy of the message it answers.
_COPY_HEAD = re.compile(rf"(?:from|sent|date|to|cc|subject):.*|{_RULE.pattern}", re.IGNORECASE)
_LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\n)+")


@dataclass(frozen=True, slots=True)
class EmailAddress:
    name: str  # the display name; '' when the header gives none
    address: str  # lower-cased; '' when the header has none

    def __post_init__(self) -> None:
        # The participant's email, which the speaker erasure matches, and one person's key.
        if self.address != self.address.lower():
            raise ValueError("an email address is lower-cased")

    def shown(self) -> str:
        """`Name <address>`, or whichever of the two the header gave."""
        if self.name and self.address:
            return f"{self.name} <{self.address}>"
        return self.name or self.address


@dataclass(frozen=True, slots=True)
class EmailMessage:
    message_id: str  # the Message-ID header without brackets, or the upstream's id; never ''
    conversation_id: str  # the upstream's conversation id; '' when it names none
    in_reply_to: str  # the id of the message it answers; '' when none
    references: tuple[str, ...]  # the ids the References header lists, oldest first
    subject: str
    sender: EmailAddress
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...]  # a blind copy is never read
    sent_at: datetime  # timezone-aware
    url: str  # the message's own link; '' when the upstream has none
    body_text: str  # the plain-text body
    headers: Mapping[str, str]  # only AUTOMATED_HEADERS, by lower-cased name
    content_type: str  # the message's own media type: `multipart/report` for a bounce
    encrypted: bool  # an encrypted body, or one signed as an opaque blob
    attachments: tuple[tuple[str, int], ...] = ()  # (name, bytes) of each; never content
    # The body is not stored (an outside sender's under the source's terms); it still
    # serves to recognize the copy a reply quotes.
    body_omitted: bool = False
    # A body sent only as HTML, as received: the writer reads it as text through the
    # document extractor into `body_text` before the thread is composed; '' otherwise.
    body_html: str = ""

    def __post_init__(self) -> None:
        if not self.message_id:
            raise ValueError("an email message needs a message id")
        if self.sent_at.utcoffset() is None:
            raise ValueError("an email message's sent_at needs a time zone")


@dataclass(frozen=True, slots=True)
class EmailThreadRecord:
    thread_key: str  # `c:<conversation id>` or `r:<root message id>`
    part: int  # 0, then 1, 2 ... for each continuation
    subject: str
    messages: tuple[EmailMessage, ...]  # oldest first; never empty
    continues: str = ""  # the part before as `<thread_key>#<part>`; '' for part 0
    # The thread's automated messages left out, those sent in this part's time.
    automated_left_out: int = 0
    # The ids of this part's messages that are automated: kept when the source includes
    # them, and their turns are a bot's.
    automated: frozenset[str] = frozenset()
    # For a continuation, the messages of the parts before that this part's messages
    # answer, and the last message of the part before, oldest first: read only to strip
    # the copies they quote, never shown.
    context: tuple[EmailMessage, ...] = ()


@dataclass(frozen=True, slots=True)
class MailThreads:
    records: tuple[EmailThreadRecord, ...]  # by thread in the order each began, then by part
    # Every automated message left out, a thread's that kept no message included.
    automated_left_out: int


@dataclass(frozen=True, slots=True)
class ComposedThread:
    text: str
    turns: tuple[Turn, ...]  # one per message the text holds; sorted, disjoint
    participants: tuple[Participant, ...]  # every sender and visible recipient, sorted
    title: str
    item_time: datetime  # when the part's last message was sent
    automated_left_out: int
    encrypted_n: int  # messages whose body is not stored because it is encrypted
    omitted_n: int  # messages whose body the source's terms leave out
    stripped_quotes: int  # quoted lines left out of the part's messages
    cut_messages: int  # the oldest messages after the first that the size bound left out

    def turn_map(self) -> TurnMap:
        """The document's turn map: a thread's turns are its messages, as a chat's are."""
        return TurnMap(
            "chat",
            "email_thread",
            self.item_time,
            "turn",
            None,
            "",
            self.title,
            self.participants,
            self.turns,
            (),
            False,
        )


def thread_records(
    messages: Iterable[EmailMessage],
    *,
    window_days: int | None = None,
    per_thread_max: int | None = None,
    automated_senders: AutomatedSenders = "exclude",
) -> MailThreads:
    """`messages` as threads, each cut into parts, one record per part.

    A message with a conversation id joins that conversation. Any other message joins the
    thread of the message it answers, named by `in_reply_to`, else by the last of its
    `references` that is a message read here, when the two were sent at most `window_days`
    apart, in either order; else it starts a thread of its own, as a forward does, whatever
    its `references` name. A message read twice counts once. Under `exclude`, the
    automated messages (`automated`) are left out and counted, and a thread with nothing
    else makes no record. A thread past `per_thread_max` messages, or whose messages span
    more than `window_days` from a part's first, continues in a further part; no part is
    empty. Both bounds default to their settings when not given."""
    if window_days is None:
        window_days = settings.knowledge_mail_thread_window_days
    if per_thread_max is None:
        per_thread_max = settings.knowledge_mail_messages_per_thread_max
    window = timedelta(days=window_days)
    known: dict[str, EmailMessage] = {}  # by id, oldest first
    for m in sorted(messages, key=lambda each: (each.sent_at, each.message_id)):
        known.setdefault(m.message_id, m)
    keys: dict[str, str] = {}
    threads: dict[str, list[EmailMessage]] = {}
    for m in known.values():
        threads.setdefault(_thread_key(m, known, keys, window), []).append(m)
    records: list[EmailThreadRecord] = []
    left_out = 0
    for key, thread in threads.items():
        answered = _answered(thread)
        machine = {m.message_id for m in thread if automated(m, answered=answered)}
        if automated_senders == "include":
            kept, left = thread, []
        else:
            kept = [m for m in thread if m.message_id not in machine]
            left = [m for m in thread if m.message_id in machine]
            left_out += len(left)
        if not kept:
            continue
        parts = _parts(kept, window, per_thread_max)
        starts = [part[0].sent_at for part in parts]
        counts = [0] * len(parts)
        for m in left:
            counts[max(0, bisect_right(starts, m.sent_at) - 1)] += 1
        subject = _REPLIED.sub("", " ".join(kept[0].subject.split())) or "(no subject)"
        earlier: dict[str, EmailMessage] = {}  # the messages of the parts before, by id
        for n, part in enumerate(parts):
            records.append(
                EmailThreadRecord(
                    thread_key=key,
                    part=n,
                    subject=subject,
                    messages=tuple(part),
                    continues=f"{key}#{n - 1}" if n else "",
                    automated_left_out=counts[n],
                    automated=frozenset(m.message_id for m in part if m.message_id in machine),
                    context=_context(part, earlier, parts[n - 1][-1]) if n else (),
                )
            )
            earlier.update((m.message_id, m) for m in part)
    return MailThreads(tuple(records), left_out)


def _thread_key(
    m: EmailMessage, known: Mapping[str, EmailMessage], keys: dict[str, str], window: timedelta
) -> str:
    """The thread `m` joins: the key of the first message up the chain of messages it
    answers among `known` (by id) that names a conversation or answers none, whatever order
    they were sent in; a chain that loops is rooted where the loop closes. `keys` holds
    each message's key once found, and gains those of `m` and its chain."""
    chain: set[str] = set()
    at = m
    while at.message_id not in keys:
        chain.add(at.message_id)
        parent = None if at.conversation_id else _parent(at, known, window)
        if parent is None or parent.message_id in chain:
            conversation = at.conversation_id
            keys[at.message_id] = f"c:{conversation}" if conversation else f"r:{at.message_id}"
            break
        at = parent
    key = keys[at.message_id]
    for message_id in chain:
        keys[message_id] = key
    return key


def _parent(
    m: EmailMessage, known: Mapping[str, EmailMessage], window: timedelta
) -> EmailMessage | None:
    """The message `m` answers among `known` when the two were sent at most `window` apart;
    None for a forward, a new conversation whatever it references."""
    if not m.in_reply_to and _FORWARD.match(m.subject):
        return None
    parent = _answered_message(m, known)
    if parent is None or abs(m.sent_at - parent.sent_at) > window:
        return None
    return parent


def _context(
    part: Sequence[EmailMessage], earlier: Mapping[str, EmailMessage], last: EmailMessage
) -> tuple[EmailMessage, ...]:
    """The messages of `earlier` (the parts before `part`) that `part`'s messages answer,
    and `last`, the part before's last message, oldest first, so `last` comes last."""
    found = {a.message_id: a for m in part if (a := _answered_message(m, earlier)) is not None}
    found[last.message_id] = last
    return tuple(sorted(found.values(), key=lambda each: (each.sent_at, each.message_id)))


def _parts(kept: Sequence[EmailMessage], window: timedelta, most: int) -> list[list[EmailMessage]]:
    """`kept` cut into parts of at most `most` messages, each within `window` of its first."""
    parts = [[kept[0]]]
    for m in kept[1:]:
        part = parts[-1]
        if len(part) >= most or m.sent_at - part[0].sent_at > window:
            parts.append([m])
        else:
            part.append(m)
    return parts


def _answered(thread: Sequence[EmailMessage]) -> bool:
    """Whether somebody answered in `thread`: a message after the first with no machine's
    marks that is no bulk mail, or that replies to one of the thread's messages from a
    sender other than the first's, as an answer relayed by a list that marks its posts
    bulk does."""
    first = _key(thread[0].sender)
    ids = {m.message_id for m in thread}
    return any(
        not _machine(m) and (not _bulk(m) or (_key(m.sender) != first and _replies_within(m, ids)))
        for m in thread[1:]
    )


def _replies_within(m: EmailMessage, ids: Collection[str]) -> bool:
    return m.in_reply_to in ids or any(r in ids for r in m.references)


def _bulk(m: EmailMessage) -> bool:
    return m.headers.get("precedence", "").strip().lower() in _BULK


def _machine(m: EmailMessage) -> bool:
    """Whether a machine sent `m` by its own marks, whoever else writes in its thread."""
    submitted = m.headers.get("auto-submitted")
    return (
        (submitted is not None and submitted.partition(";")[0].strip().lower() not in ("", "no"))
        or "x-autoreply" in m.headers
        or "x-autorespond" in m.headers
        or _machine_address(m.sender)
        or m.content_type == "multipart/report"
    )


def _machine_address(who: EmailAddress) -> bool:
    """Whether only machines send from `who`: a no-reply or mailer local part, with any
    `+tag`."""
    return who.address.partition("@")[0].partition("+")[0] in AUTOMATED_LOCAL_PARTS


def automated(m: EmailMessage, *, answered: bool) -> bool:
    """Whether `m` is automated mail: `auto-submitted` other than `no`, an auto-reply
    header, a no-reply or mailer address, or a delivery report; or bulk or junk mail
    (`precedence`) when `answered` is false, so nobody answered in its thread."""
    return _machine(m) or (not answered and _bulk(m))


def compose_thread(
    record: EmailThreadRecord, *, max_bytes: int = DOCUMENT_MAX_BYTES
) -> ComposedThread:
    """The part's document.

    The text is a head (`# <subject>`, the participants, and for a continuation the part it
    continues), then per message, oldest first, `<sender> wrote at <time>:` over its own
    text: the body without the history it quotes (`strip_quotes`, against the message it
    answers, else the one before it, in this part or, for a continuation, the part before)
    and without its signature, then its attachments' names and sizes. An encrypted body,
    or one the source's terms leave out, keeps its turn with a line that says so. Past
    `max_bytes` the head and the first message stay, the oldest messages after it leave
    first and one line counts them; no block is cut. A message whose HTML body was not yet
    read as text is refused, so no markup is stored."""
    if any(m.body_html for m in record.messages):
        raise ValueError("an HTML body is read as text before its thread is composed")
    shown, index, participants = _participants(record)
    head = [f"# {record.subject}"]
    if shown:
        head.append("Participants: " + ", ".join(who.shown() for who in shown))
    if record.continues:
        head.append(f"Continues: {record.continues}")
    blocks: list[tuple[str, EmailMessage]] = []
    stripped = encrypted = omitted = 0
    known = {m.message_id: m for m in (*record.context, *record.messages)}
    previous = record.context[-1] if record.context else None
    for m in record.messages:
        if m.encrypted:
            encrypted += 1
            text = ENCRYPTED_TEXT
        elif m.body_omitted:
            omitted += 1
            text = OMITTED_TEXT
        else:
            parent = _answered_message(m, known) or previous
            quoted = parent.body_text if parent is not None and not parent.encrypted else ""
            text, n = strip_quotes(m.body_text, quoted)
            stripped += n
            text = _LEADING_BLANK_LINES.sub("", strip_signature(text)).rstrip() or NO_NEW_TEXT
        blocks.append((_block(m, text), m))
        previous = m
    parts, cut = fit_blocks([("\n".join(head), None), blocks[0]], blocks[1:], _omitted, max_bytes)
    turns = tuple(
        Turn(
            n,
            by.sender.name or by.sender.address,
            index.get(_key(by.sender), -1),
            None,
            None,
            by.sent_at.astimezone(UTC),
            start,
            end,
            source_fields.stored_link(by.url) or "",
            None,
            author_kind="bot" if by.message_id in record.automated else "person",
        )
        for n, (start, end, by) in enumerate(block_spans(parts), 1)
    )
    return ComposedThread(
        text="\n\n".join(text for text, _ in parts),
        turns=turns,
        participants=participants,
        title=record.subject,
        item_time=record.messages[-1].sent_at.astimezone(UTC),
        automated_left_out=record.automated_left_out,
        encrypted_n=encrypted,
        omitted_n=omitted,
        stripped_quotes=stripped,
        cut_messages=cut,
    )


def _key(who: EmailAddress) -> str:
    """Who `who` is across a thread: the address, else the name; '' for neither."""
    if who.address:
        return who.address
    name = normalize_name(who.name)
    return f"name:{name}" if name else ""


def _participants(
    record: EmailThreadRecord,
) -> tuple[tuple[EmailAddress, ...], dict[str, int], tuple[Participant, ...]]:
    """Every sender and visible recipient of the part, once each with the first name given
    for them, sorted as the head shows them; each one's index by `_key`; and the turn map's
    participants, an address only machines send from marked as no person's."""
    found: dict[str, EmailAddress] = {}
    for m in record.messages:
        for who in (m.sender, *m.to, *m.cc):
            key = _key(who)
            if key and not (key in found and found[key].name):
                found[key] = who
    order = sorted(found, key=lambda k: (found[k].shown().casefold(), k))
    shown = tuple(found[k] for k in order)
    return (
        shown,
        {k: i for i, k in enumerate(order)},
        tuple(Participant(a.name or a.address, a.address, "", _machine_address(a)) for a in shown),
    )


def _answered_message(m: EmailMessage, known: Mapping[str, EmailMessage]) -> EmailMessage | None:
    """The message `m` answers among `known` (by id): the one `in_reply_to` names, else the
    last one its references name; None when neither is known."""
    for ref in (m.in_reply_to, *reversed(m.references)):
        if ref != m.message_id and (found := known.get(ref)) is not None:
            return found
    return None


def _block(m: EmailMessage, text: str) -> str:
    when = f"{m.sent_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
    lines = [f"{m.sender.shown() or 'Unknown sender'} wrote at {when}:", text]
    if m.attachments:
        named = (f"{' '.join(name.split()) or 'unnamed'} ({_size(n)})" for name, n in m.attachments)
        lines.append("Attachments: " + ", ".join(named))
    return "\n".join(lines)


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{round(n / 1024)} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _omitted(count: int) -> str:
    return f"{count} earlier message{' is' if count == 1 else 's are'} not included."


def strip_signature(text: str) -> str:
    """`text` up to its signature: from the first line that is the standard delimiter
    `-- ` on, nothing is kept."""
    lines = text.split("\n")
    if SIGNATURE_DELIMITER not in lines:
        return text
    return "\n".join(lines[: lines.index(SIGNATURE_DELIMITER)])


def strip_quotes(body: str, parent_body: str = "") -> tuple[str, int]:
    """`body` without the history it quotes, and how many lines of text that left out.

    Only the first `MAX_QUOTE_SCAN` characters are read: a message's own text leads its
    body, and what runs past them is left out as history. Then, in order:
    - with `parent_body`, the body of the message it answers, the longest run of last lines
      whose words end the parent's words goes, with the header lines (`From:`, `Sent:` and
      the like) a client writes above such a copy, when a `From:` line names it or it
      holds the parent's every word below text of the message's own;
    - a forwarded or original-message separator line drops itself and every line after it;
      so does a reply header (`On <when>, <who> wrote:`, on one line or wrapped over two)
      unless an answer follows the lines it quotes above any signature or rule line;
    - the trailing lines that begin with `>` go;
    - a reply header with one quoted block right under it and one answer below, as in a
      bottom post, goes with that block; an inline reply, whose quotes and answers
      alternate, keeps both.
    The last lines the body shares with `parent_body`, such as a footer or a disclaimer a
    list or a gateway adds to both, may stand below that history: the steps also read the
    lines above them, and history found there takes them along. Blank lines are never
    counted."""
    body = body.replace("\r\n", "\n")
    dropped = 0
    if len(body) > MAX_QUOTE_SCAN:
        end = body.rfind("\n", 0, MAX_QUOTE_SCAN)
        end = end if end > 0 else MAX_QUOTE_SCAN
        dropped = _text_lines(body[end:].split("\n"))
        body = body[:end]
    lines = body.split("\n")
    # The parent's words, read once: per line of text, and as one run.
    tail = parent_body[-MAX_QUOTE_SCAN:]
    their_lines = [words for line in tail.split("\n") if (words := line.split())]
    theirs = tail.split()
    end = _own_end(lines, theirs)
    if theirs and (shared := _shared_ending(lines, their_lines)) < len(lines):
        above = _own_end(lines[:shared], theirs)
        if _text_lines(lines[above:shared]):
            end = min(end, above)
    own = lines[:end]
    dropped += _text_lines(lines[end:])
    if (post := _bottom_post(own)) is not None:
        dropped += _text_lines(own[post])
        del own[post]
    return "\n".join(own), dropped


def _own_end(lines: Sequence[str], theirs: list[str]) -> int:
    """How many of `lines` hold the message's own text: those above the copy of the
    parent's words `theirs` that ends them, above a separator or a reply header that no
    answer follows, and above the trailing quoted and blank lines."""
    end = len(lines)
    if theirs:
        copy = _copy_start(lines, theirs)
        end = end if copy is None else copy
    history = _history_start(lines[:end])
    end = end if history is None else history
    while end and (not lines[end - 1].strip() or _quoted(lines[end - 1])):
        end -= 1
    return end


def _shared_ending(lines: Sequence[str], their_lines: Sequence[list[str]]) -> int:
    """Where the last lines of text of `lines` that also end the parent's lines of text
    `their_lines` (each one's words), word for word and in order, start; len(lines) when
    the last ones differ. Blank lines are skipped in `lines`."""
    left = len(their_lines)
    start = len(lines)
    for i in range(len(lines) - 1, -1, -1):
        words = lines[i].split()
        if not words:
            continue
        if not left or their_lines[left - 1] != words:
            break
        left -= 1
        start = i
    return start


def _text_lines(lines: Iterable[str]) -> int:
    return sum(1 for line in lines if line.strip())


def _quoted(line: str) -> bool:
    return line.lstrip().startswith(">")


def _reply_header(lines: Sequence[str], i: int) -> int:
    """How many lines the reply header at `lines[i]` takes, on one line or wrapped over
    two; 0 when none starts there."""
    s = lines[i].strip()
    if not s.startswith("On "):
        return 0
    if _REPLY_HEADER.fullmatch(s):
        return 1
    wrapped = i + 1 < len(lines) and _REPLY_HEADER.fullmatch(f"{s} {lines[i + 1].strip()}")
    return 2 if wrapped else 0


def _history_start(lines: Sequence[str]) -> int | None:
    """The first line that starts quoted history: a separator, or a reply header that no
    answer follows; None when there is none."""
    answers: list[int] | None = None
    for i, line in enumerate(lines):
        if _SEPARATOR.fullmatch(line.strip()):
            return i
        if size := _reply_header(lines, i):
            if answers is None:
                answers = _answers_below(lines)
            if not answers[i + size]:
                return i
    return None


def _bottom_post(lines: Sequence[str]) -> slice | None:
    """The first reply header of `lines` and the quoted block right under it when exactly
    one answer stands below them, as in a bottom post, whose answer is the message's own
    text. None when there is no such header, when text stands right under it, or when
    more answers stand below it, as in an inline reply, whose quotes the answers need."""
    for i in range(len(lines)):
        if size := _reply_header(lines, i):
            break
    else:
        return None
    stop = i + size
    while stop < len(lines) and not lines[stop].strip():
        stop += 1
    if stop == len(lines) or not _quoted(lines[stop]) or _answers_below(lines)[stop] != 1:
        return None
    while stop < len(lines) and (not lines[stop].strip() or _quoted(lines[stop])):
        stop += 1
    return slice(i, stop)


def _answers_below(lines: Sequence[str]) -> list[int]:
    """For each place in `lines`, how many answers stand below it: lines of text that are
    not quoted right after one that is (blank lines aside), above any signature or rule
    line, so a signature, a list's footer or a copy's header is no answer. One pass from
    the end."""
    below = [0] * (len(lines) + 1)
    text_next = False  # the next line of text below is not quoted
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        s = line.strip()
        if line == SIGNATURE_DELIMITER or _RULE.fullmatch(s):
            text_next = False
            continue
        if not s:
            below[i] = below[i + 1]
            continue
        quoted = _quoted(line)
        below[i] = below[i + 1] + (quoted and text_next)
        text_next = not quoted
    return below


def _copy_start(lines: Sequence[str], theirs: list[str]) -> int | None:
    """Where the copy of the parent's words `theirs` that ends `lines` starts, with the
    header lines a client writes above it when they name a sender; None when there is no
    such copy. A copy counts when such header lines name its sender, or when it holds the
    parent's every word below a line of the message's own text: a sign-off two messages
    share is no copy, nor is a short answer that says what the one it answers said. Words
    are compared whole, so a copy wrapped differently still matches."""
    left = len(theirs)
    start = None
    for i in range(len(lines) - 1, -1, -1):
        words = lines[i].split()
        if len(words) > left or theirs[left - len(words) : left] != words:
            break
        if words:
            left -= len(words)
            start = i
    if start is None:
        return None
    top, named = start, False
    while top:
        s = lines[top - 1].strip()
        if s and not _COPY_HEAD.fullmatch(s):
            break
        top -= 1
        named = named or s.lower().startswith("from:")
    if named:
        return top
    # An unnamed copy that opens the body is the message's own text.
    return start if left == 0 and top else None


__all__ = [
    "AUTOMATED_HEADERS",
    "AUTOMATED_LOCAL_PARTS",
    "ENCRYPTED_TEXT",
    "MAX_QUOTE_SCAN",
    "NO_NEW_TEXT",
    "OMITTED_TEXT",
    "SIGNATURE_DELIMITER",
    "AutomatedSenders",
    "ComposedThread",
    "EmailAddress",
    "EmailMessage",
    "EmailThreadRecord",
    "MailThreads",
    "automated",
    "compose_thread",
    "strip_quotes",
    "strip_signature",
    "thread_records",
]
