"""One mail composer for every mail engine: messages grouped into threads, one document per
thread part with a citable turn per message, quoted history and signatures stripped,
automated mail left out and counted, and long threads continued."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.domain.discussion import discussion_kind
from server.knowledge.domain.kinds.mail import (
    ENCRYPTED_TEXT,
    MAX_QUOTE_SCAN,
    NO_NEW_TEXT,
    OMITTED_TEXT,
    EmailAddress,
    EmailMessage,
    EmailThreadRecord,
    automated,
    compose_thread,
    strip_quotes,
    strip_signature,
    thread_records,
)
from server.settings import settings

SENT = datetime(2025, 3, 4, 9, 30, tzinfo=UTC)
ANA = EmailAddress("Ana Ruiz", "ana@example.com")
BEN = EmailAddress("Ben Ode", "ben@example.com")
TEAM = EmailAddress("", "team@example.com")
BOUNDS = {"window_days": 30, "per_thread_max": 1_000}


def _message(n: int, body: str = "", *, sender: EmailAddress = ANA, **fields) -> EmailMessage:
    values = dict(
        message_id=f"m{n}@example.com",
        conversation_id="",
        in_reply_to="",
        references=(),
        subject="Launch plan",
        sender=sender,
        to=(TEAM,),
        cc=(),
        sent_at=SENT + timedelta(minutes=n),
        url=f"https://mail.example.com/m/{n}",
        body_text=body or f"Message {n} says something new.",
        headers={},
        content_type="text/plain",
        encrypted=False,
    )
    return EmailMessage(**(values | fields))


def _reply(n: int, body: str, parent: EmailMessage, **fields) -> EmailMessage:
    return _message(
        n,
        body,
        in_reply_to=parent.message_id,
        references=(*parent.references, parent.message_id),
        subject=f"Re: {parent.subject}",
        **fields,
    )


def _quoted(parent: EmailMessage) -> str:
    """How a client quotes `parent` under a reply: a reply header, then its lines marked."""
    header = f"On Tue, Mar 4, 2025 at 9:30 AM {parent.sender.shown()} wrote:"
    return header + "\n" + "\n".join(f"> {line}" for line in parent.body_text.split("\n"))


def _chain(count: int, *, bottom: bool = False) -> list[EmailMessage]:
    """A reply chain of `count` messages, Ana and Ben by turns, each reply quoting all
    before it under a reply header and signing off: above the quotes, or below them when
    `bottom`."""
    first = _message(0, "Shall we launch on Monday?\n\n-- \nAna Ruiz\nAcme")
    chain = [first]
    for n in range(1, count):
        sender = BEN if n % 2 else ANA
        own = f"Answer {n}: agreed, with change {n}.\n\n-- \n{sender.name}"
        quoted = _quoted(chain[-1])
        body = f"{quoted}\n\n{own}" if bottom else f"{own}\n\n{quoted}"
        chain.append(_reply(n, body, chain[-1], sender=sender))
    return chain


def _one(messages: list[EmailMessage], **options) -> EmailThreadRecord:
    [record] = thread_records(messages, **(BOUNDS | options)).records
    return record


def test_a_twelve_message_thread_is_one_document_of_twelve_turns() -> None:
    chain = _chain(12)
    record = _one(chain)
    composed = compose_thread(record)
    assert record.thread_key == "r:m0@example.com" and record.part == 0
    assert len(composed.turns) == 12
    for turn, m in zip(composed.turns, chain, strict=True):
        assert (turn.speaker, turn.said_at, turn.permalink) == (m.sender.name, m.sent_at, m.url)
        assert composed.text[turn.char_start : turn.char_end].startswith(
            f"{m.sender.shown()} wrote at {m.sent_at:%Y-%m-%dT%H:%M:%SZ}:\n"
        )
        assert turn.author_kind == "person"
        assert composed.participants[turn.speaker_ref].email == m.sender.address
    assert composed.stripped_quotes > 0
    assert composed.text.startswith(
        "# Launch plan\nParticipants: Ana Ruiz <ana@example.com>, Ben Ode <ben@example.com>, "
        "team@example.com\n\n"
    )
    assert [p.email for p in composed.participants] == [
        "ana@example.com",
        "ben@example.com",
        "team@example.com",
    ]
    assert composed.title == "Launch plan"
    assert composed.item_time == chain[-1].sent_at
    turn_map = composed.turn_map()
    assert (turn_map.kind, turn_map.item_type, turn_map.topic) == (
        "chat",
        "email_thread",
        "Launch plan",
    )
    assert discussion_kind({"source_item_type": "email_thread"}) == "chat"


@pytest.mark.parametrize("bottom", [False, True], ids=["top-posted", "bottom-posted"])
def test_each_turn_holds_only_its_own_text(bottom: bool) -> None:
    chain = _chain(12, bottom=bottom)
    composed = compose_thread(_one(chain))
    bodies = [composed.text[t.char_start : t.char_end].split("\n", 1)[1] for t in composed.turns]
    assert bodies == [
        "Shall we launch on Monday?",
        *(f"Answer {n}: agreed, with change {n}." for n in range(1, 12)),
    ]
    # Every reply quoted all the messages before it, each with its signature.
    assert "wrote:\n" not in composed.text.replace(" wrote at ", "")
    assert not any(line.startswith(">") for line in composed.text.split("\n"))
    assert "Acme" not in composed.text
    assert composed.stripped_quotes > 0


def test_a_copy_of_the_parent_without_markers_is_stripped_against_its_body() -> None:
    first = _message(0, "The budget is approved.\nPlease book the venue.")
    copied = (
        "Booked for Friday.\n\n________________________________\nFrom: Ana Ruiz\n"
        "Sent: Tuesday, March 4, 2025 9:30 AM\nTo: Team\nSubject: Launch plan\n\n"
        "The budget is approved. Please book\nthe venue."
    )
    reply = _reply(1, copied, first, sender=BEN)
    assert strip_quotes(copied, first.body_text) == ("Booked for Friday.", 7)
    composed = compose_thread(_one([first, reply]))
    assert composed.text.endswith("wrote at 2025-03-04T09:31:00Z:\nBooked for Friday.")
    # Without the parent, the markers alone cannot tell the copy from the reply.
    assert strip_quotes(copied) == (copied, 0)


def test_a_sign_off_two_messages_share_is_no_copy() -> None:
    parent = "Can you review the draft?\n\nThanks,\nAna"
    own = "Done, two comments inline.\n\nThanks,\nAna"
    assert strip_quotes(own, parent) == (own, 0)


def test_an_answer_that_says_what_its_parent_said_is_no_copy() -> None:
    for vote in ("+1", "Thanks!", "Agreed.\n\nBen"):
        assert strip_quotes(vote, vote) == (vote, 0)
    # A `From:` line above it still names a copy, whatever stands above that.
    assert strip_quotes("From: Ana Ruiz\n\n+1", "+1") == ("", 2)
    first = _message(0, "+1")
    composed = compose_thread(_one([first, _reply(1, "+1", first, sender=BEN)]))
    assert composed.text.endswith("Z:\n+1") and composed.stripped_quotes == 0


def test_quote_markers_and_what_they_leave() -> None:
    header = "On Mon, Mar 3, 2025 at 9:00 AM Ana Ruiz <ana@example.com> wrote:"
    body = f"Yes.\n\n{header}\n> Is it on?\n>\n> Ana"
    assert strip_quotes(body) == ("Yes.", 4)
    # A reply header a client wraps over two lines.
    wrapped = (
        "Yes.\n\nOn Mon, Mar 3, 2025 at 9:00 AM Ana Ruiz <\nana@example.com> wrote:\n> Is it on?"
    )
    assert strip_quotes(wrapped) == ("Yes.", 3)
    # Original and forwarded messages below a separator.
    for separator in ("-----Original Message-----", "---------- Forwarded message ---------"):
        assert strip_quotes(f"See below.\n{separator}\nFrom: Ana\nOld text") == ("See below.", 3)
    assert strip_quotes("FYI\n\nBegin forwarded message:\n\nOld text") == ("FYI", 2)
    # Trailing quoted lines without a header.
    assert strip_quotes("Agreed.\n> earlier\n\n> more\n") == ("Agreed.", 2)


def test_a_bottom_post_keeps_only_the_answer_below_its_quotes() -> None:
    header = "On Mon, Mar 3, 2025, Ana wrote:"
    body = f"{header}\n> Can we ship Monday?\n> Docs too?\n\nYes, Monday works."
    parent = "Can we ship Monday?\nDocs too?"
    assert strip_quotes(body, parent) == ("Yes, Monday works.", 3)
    assert strip_quotes(body) == ("Yes, Monday works.", 3)
    # Text above the header stays, and the signature goes after.
    above = f"Short note.\n\n{header}\n> Can we ship Monday?\n\nYes.\n\n-- \nBen"
    assert strip_quotes(above) == ("Short note.\n\nYes.\n\n-- \nBen", 2)
    # Text between the header and the quotes is no bottom post: nothing is dropped.
    loose = f"{header}\nsee below\n> Can we ship Monday?\nYes."
    assert strip_quotes(loose) == (loose, 0)


def test_an_inline_reply_keeps_its_answers() -> None:
    body = (
        "On Mon, Mar 3, 2025, Ana Ruiz <ana@example.com> wrote:\n"
        "> Can we ship Monday?\nYes.\n> And the docs?\nTuesday.\n> Thanks"
    )
    text, dropped = strip_quotes(body)
    assert text == body.rsplit("\n", 1)[0]
    assert dropped == 1
    # A signature below the quotes is no answer: it goes with them.
    signed = "Yes.\n\nOn Mon, Ana wrote:\n> Can we ship Monday?\n\n-- \nBen"
    assert strip_quotes(signed) == ("Yes.", 4)


def test_a_footer_below_the_quotes_goes_with_them() -> None:
    header = "On Mon, Mar 3, 2025 at 9:00 AM Ana Ruiz <ana@example.com> wrote:"
    footer = f"{'_' * 47}\nteam mailing list\nteam@lists.example.com"
    # A list's footer below its rule line is no inline answer.
    assert strip_quotes(f"Sounds good.\n\n{header}\n> Can we ship?\n\n{footer}") == (
        "Sounds good.",
        5,
    )
    # A disclaimer without a rule line that a gateway adds to both messages.
    disclaimer = "This message is confidential."
    parent = f"Can we ship?\n\n{disclaimer}"
    reply = f"Sounds good.\n\n{header}\n> Can we ship?\n>\n> {disclaimer}\n\n{disclaimer}"
    assert strip_quotes(reply, parent) == ("Sounds good.", 5)
    # An unmarked copy of the parent, with the disclaimer added again below it.
    copied = f"Booked.\n\nFrom: Ana Ruiz\nSent: Tuesday, March 4, 2025\n\n{parent}\n\n{disclaimer}"
    assert strip_quotes(copied, parent) == ("Booked.", 5)
    # Under a message that quotes nothing, the shared ending is its own.
    own = f"Shipped.\n\n{disclaimer}"
    assert strip_quotes(own, parent) == (own, 0)


def test_a_message_of_only_quotes_says_it_has_no_new_text() -> None:
    first = _message(0, "Is the room booked?")
    only_quotes = _reply(1, _quoted(first), first, sender=BEN)
    composed = compose_thread(_one([first, only_quotes]))
    assert composed.text.endswith(f"wrote at 2025-03-04T09:31:00Z:\n{NO_NEW_TEXT}")
    assert len(composed.turns) == 2


def test_the_signature_is_everything_after_the_standard_delimiter() -> None:
    assert strip_signature("Yes.\n-- \nBen Ode\nAcme") == "Yes."
    assert strip_signature("Yes.\n--\nnot a delimiter") == "Yes.\n--\nnot a delimiter"
    assert strip_signature("Yes.") == "Yes."


def test_a_quoted_body_is_read_to_the_scan_bound() -> None:
    own = "Short answer: yes."
    quote = "> an earlier line\n"
    lines = 300_000 // len(quote) + 1
    body = own + "\n" + quote * lines
    assert len(body) > 300_000
    assert strip_quotes(body) == (own, lines)
    # Past the bound, the text is left out unread: a reply header there is never looked for.
    long_own = "word " * (MAX_QUOTE_SCAN // 5) + "\nlast line\nOn Mon, Ana wrote:\n> old"
    text, dropped = strip_quotes(long_own)
    assert (text, dropped) == (long_own[:MAX_QUOTE_SCAN], 3)


def test_automated_mail_is_left_out_by_default_and_counted() -> None:
    question = _message(0, "Who owns the launch checklist?")
    out_of_office = _reply(
        1,
        "I am away until Monday.",
        question,
        sender=BEN,
        headers={"auto-submitted": "auto-replied"},
    )
    bounce = _reply(
        2,
        "Delivery failed.",
        question,
        sender=EmailAddress("Mail Delivery Subsystem", "mailer-daemon@example.com"),
        content_type="multipart/report",
    )
    notice = _message(3, "This week's digest.", subject="Digest", headers={"precedence": "bulk"})
    found = thread_records([question, out_of_office, bounce, notice], **BOUNDS)
    assert found.automated_left_out == 3
    [record] = found.records
    assert record.messages == (question,) and record.automated_left_out == 2
    included = thread_records(
        [question, out_of_office, bounce, notice], automated_senders="include", **BOUNDS
    )
    assert included.automated_left_out == 0
    assert [len(r.messages) for r in included.records] == [3, 1]
    composed = compose_thread(included.records[0])
    assert [t.author_kind for t in composed.turns] == ["person", "bot", "bot"]
    # A person's auto-reply is a bot's turn; only a machine's address is a machine.
    assert [p.non_human for p in composed.participants] == [False, False, True, False]


def test_which_mail_is_automated() -> None:
    def marked(answered: bool = False, **fields) -> bool:
        return automated(_message(0, **fields), answered=answered)

    assert not marked()
    assert marked(headers={"auto-submitted": "auto-generated; owner=x"})
    assert not marked(headers={"auto-submitted": "no"})
    assert marked(headers={"x-autoreply": "yes"}) and marked(headers={"x-autorespond": ""})
    for local in ("no-reply", "noreply", "do-not-reply", "donotreply", "postmaster"):
        assert marked(sender=EmailAddress("", f"{local}+tag@example.com"))
    assert marked(content_type="multipart/report")
    for precedence in ("bulk", "Junk"):
        assert marked(headers={"precedence": precedence})
        assert not marked(answered=True, headers={"precedence": precedence})
    # A list manager stamps `list` on every post it relays, a person's included.
    assert not marked(headers={"precedence": "list"})


def test_bulk_mail_that_only_its_sender_follows_up_is_left_out() -> None:
    builds = EmailAddress("Build bot", "builds@example.com")
    bulk = {"headers": {"precedence": "bulk"}}
    digest = _message(0, "This week's digest.", conversation_id="digests", **bulk)
    again = _message(1, "Next week's digest.", conversation_id="digests", **bulk)
    failed = _message(2, "Build failed.", subject="Build", sender=builds, **bulk)
    still = _reply(3, "Build failed again.", failed, sender=builds, **bulk)
    found = thread_records([digest, again, failed, still], **BOUNDS)
    assert (found.records, found.automated_left_out) == ((), 4)


def test_list_posts_are_kept_whether_or_not_anybody_answered() -> None:
    relayed = {"headers": {"precedence": "list"}}
    post = _message(0, "Release notes are up.", **relayed)
    answer = _reply(1, "Thanks, one typo.", post, sender=BEN, **relayed)
    lone = _message(2, "Is the wiki down?", subject="Wiki", **relayed)
    again = _reply(3, "It still is.", lone, **relayed)
    found = thread_records([post, answer, lone, again], **BOUNDS)
    assert found.automated_left_out == 0
    assert [r.messages for r in found.records] == [(post, answer), (lone, again)]


def test_messages_with_a_conversation_id_group_by_it() -> None:
    a = _message(0, conversation_id="conv-1")
    b = _message(1, conversation_id="conv-1", subject="Re: Launch plan")
    c = _message(2, conversation_id="conv-2", subject="Other")
    records = thread_records([c, b, a], **BOUNDS).records
    assert [(r.thread_key, len(r.messages)) for r in records] == [("c:conv-1", 2), ("c:conv-2", 1)]


def test_reply_headers_link_a_thread_inside_the_window() -> None:
    first = _message(0)
    by_reference = _message(
        1, references=("unknown@example.com", first.message_id, "other@example.com")
    )
    late = _reply(31 * 24 * 60, "Picking this up again.", first)
    records = thread_records([first, by_reference, late], **BOUNDS).records
    assert [(r.thread_key, [m.message_id for m in r.messages]) for r in records] == [
        ("r:m0@example.com", ["m0@example.com", "m1@example.com"]),
        # Past the window after the message it answers: a thread of its own.
        (f"r:{late.message_id}", [late.message_id]),
    ]


def test_a_forward_and_an_orphan_start_their_own_threads() -> None:
    first = _message(0)
    forward = _message(1, subject="Fwd: Launch plan", references=(first.message_id,))
    re_forward = _message(2, subject="Re: FW: Launch plan", references=(first.message_id,))
    orphan = _message(3, in_reply_to="missing@example.com", subject="Re: Launch plan")
    records = thread_records([first, forward, re_forward, orphan], **BOUNDS).records
    assert [r.thread_key for r in records] == [
        f"r:{m.message_id}" for m in (first, forward, re_forward, orphan)
    ]
    assert records[1].subject == "Fwd: Launch plan"
    assert records[3].subject == "Launch plan"


def test_a_reply_dated_before_the_message_it_answers_stays_in_its_thread() -> None:
    first = _message(0, "Can we ship on Monday?")
    second = _reply(5, "Monday works.\nThe docs need a day more.", first, sender=BEN)
    copied = f"Then Tuesday.\n\nFrom: Ben Ode\nSent: Tuesday, March 4, 2025\n\n{second.body_text}"
    # The sender's clock runs a minute slow.
    early = _reply(4, copied, second)
    record = _one([first, second, early])
    assert (record.thread_key, record.messages) == ("r:m0@example.com", (first, early, second))
    composed = compose_thread(record)
    turn = composed.turns[1]
    assert composed.text[turn.char_start : turn.char_end].endswith("Z:\nThen Tuesday.")


def test_replies_that_answer_each_other_make_one_thread() -> None:
    a = _message(0, in_reply_to="m1@example.com")
    b = _message(1, in_reply_to="m0@example.com")
    assert [r.messages for r in thread_records([a, b], **BOUNDS).records] == [(a, b)]
    itself = _message(2, in_reply_to="m2@example.com")
    assert thread_records([itself], **BOUNDS).records[0].thread_key == "r:m2@example.com"


def test_a_message_read_twice_counts_once() -> None:
    first = _message(0)
    assert thread_records([first, first], **BOUNDS).records[0].messages == (first,)


def test_a_long_thread_continues_in_linked_parts() -> None:
    messages = [_message(n, conversation_id="big") for n in range(2_500)]
    records = thread_records(messages, **BOUNDS).records
    assert [(r.part, len(r.messages), r.continues) for r in records] == [
        (0, 1_000, ""),
        (1, 1_000, "c:big#0"),
        (2, 500, "c:big#1"),
    ]
    assert {r.subject for r in records} == {"Launch plan"}
    second = compose_thread(records[1])
    assert second.text.startswith(
        "# Launch plan\nParticipants: Ana Ruiz <ana@example.com>, team@example.com\n"
        "Continues: c:big#0\n\n"
    )
    assert second.turns[0].said_at == messages[1_000].sent_at


def test_a_continuation_strips_copies_against_the_parts_before() -> None:
    first = _message(0, "The budget is approved.\nPlease book the venue.", conversation_id="c")
    aside = _message(1, "Unrelated note.", conversation_id="c", sender=BEN)
    copy = f"From: Ana Ruiz\nSent: Tuesday, March 4, 2025\n\n{first.body_text}"
    answer = _reply(2, f"Booked for Friday.\n\n{copy}", first, conversation_id="c", sender=BEN)
    _, second = thread_records([first, aside, answer], window_days=30, per_thread_max=2).records
    assert second.context == (first, aside)
    assert compose_thread(second).text.endswith("Z:\nBooked for Friday.")
    # A first message that names no parent is read against the last of the part before.
    unlinked = _message(1, f"Booked for Friday.\n\n{copy}", conversation_id="c", sender=BEN)
    _, later = thread_records([first, unlinked], window_days=30, per_thread_max=1).records
    assert later.context == (first,)
    assert compose_thread(later).text.endswith("Z:\nBooked for Friday.")


def test_a_thread_spanning_more_than_the_window_is_cut_at_it() -> None:
    day = 24 * 60
    first = _message(0)
    second = _reply(20 * day, "Three weeks on.", first)
    third = _reply(40 * day, "Six weeks on.", second)
    bounce = _reply(41 * day, "Undeliverable.", third, content_type="multipart/report")
    records = thread_records([first, second, third, bounce], **BOUNDS).records
    assert [[m.message_id for m in r.messages] for r in records] == [
        [first.message_id, second.message_id],
        [third.message_id],
    ]
    assert [r.automated_left_out for r in records] == [0, 1]


def test_the_bounds_default_to_their_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    monkeypatch.setattr(settings, "knowledge_mail_thread_window_days", 1)
    messages = [_message(n, conversation_id="c") for n in range(25)]
    assert [len(r.messages) for r in thread_records(messages).records] == [10, 10, 5]
    late = _reply(2 * 24 * 60, "Two days later.", messages[0], conversation_id="")
    assert len(thread_records([messages[0], late]).records) == 2


def test_encrypted_and_omitted_bodies_keep_their_turns() -> None:
    first = _message(0, "Plain words.")
    sealed = _reply(1, "", first, encrypted=True)
    outside = _reply(2, "Words from outside.", first, sender=BEN, body_omitted=True)
    composed = compose_thread(_one([first, sealed, outside]))
    assert len(composed.turns) == 3
    assert (composed.encrypted_n, composed.omitted_n) == (1, 1)
    assert f"wrote at 2025-03-04T09:31:00Z:\n{ENCRYPTED_TEXT}" in composed.text
    assert composed.text.endswith(f"wrote at 2025-03-04T09:32:00Z:\n{OMITTED_TEXT}")
    assert "Words from outside" not in composed.text


def test_an_omitted_body_still_strips_the_copy_a_reply_quotes() -> None:
    outside = _message(0, "Our offer stands until Friday.", sender=BEN, body_omitted=True)
    reply = _reply(1, f"We accept.\n\n{_quoted(outside)}", outside)
    composed = compose_thread(_one([outside, reply]))
    assert "Our offer" not in composed.text
    assert composed.text.endswith("wrote at 2025-03-04T09:31:00Z:\nWe accept.")


def test_attachments_are_named_with_their_sizes() -> None:
    m = _message(
        0, "See attached.", attachments=(("plan.pdf", 12_800), ("a\nb.png", 300), ("", 3_000_000))
    )
    composed = compose_thread(_one([m]))
    assert composed.text.endswith(
        "See attached.\nAttachments: plan.pdf (12 KB), a b.png (300 B), unnamed (2.9 MB)"
    )


def test_the_size_bound_leaves_out_the_oldest_messages_after_the_first() -> None:
    messages = [_message(n, f"Message {n}: " + "x" * 200, conversation_id="c") for n in range(10)]
    record = _one(messages)
    whole = compose_thread(record)
    second_block = whole.text[whole.turns[1].char_start : whole.turns[1].char_end]
    # Room for all but three blocks, and none for the line that counts them: four go.
    bound = len(whole.text.encode()) - 3 * (len(second_block.encode()) + 2)
    composed = compose_thread(record, max_bytes=bound)
    assert len(composed.text.encode()) <= bound
    assert composed.cut_messages == 4
    assert "4 earlier messages are not included." in composed.text
    assert [t.said_at for t in composed.turns] == [m.sent_at for m in (messages[0], *messages[5:])]
    assert [t.turn_id for t in composed.turns] == list(range(1, 7))
    for turn in composed.turns:
        assert composed.text[turn.char_start : turn.char_end].startswith("Ana Ruiz <")


def test_a_single_message_past_the_size_bound_is_kept_whole() -> None:
    composed = compose_thread(_one([_message(0, "x" * 500)]), max_bytes=100)
    assert (composed.cut_messages, len(composed.turns)) == (0, 1)
    assert "not included" not in composed.text


def test_a_link_that_is_no_https_link_is_not_kept() -> None:
    m = _message(0, url="javascript:alert(1)")
    assert compose_thread(_one([m])).turns[0].permalink == ""


def test_a_message_needs_an_id_a_zoned_time_and_lower_cased_addresses() -> None:
    with pytest.raises(ValueError, match="message id"):
        _message(0, message_id="")
    with pytest.raises(ValueError, match="time zone"):
        _message(0, sent_at=datetime(2025, 3, 4, 9, 30))
    with pytest.raises(ValueError, match="lower-cased"):
        EmailAddress("Ana Ruiz", "Ana@Example.com")
