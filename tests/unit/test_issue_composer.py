"""One issue composer for every tracker: five head lines, clean Markdown outside code, and
a citable turn for the body and for each comment."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from server.knowledge.app import discussion_hits
from server.knowledge.domain.discussion import CitedSpan, Participant, discussion_kind
from server.knowledge.domain.kinds.issues import (
    IgnoreLists,
    IssueComment,
    IssueRecord,
    clean_markdown,
    compose_issue,
)

OPENED = datetime(2025, 3, 4, 9, 30, tzinfo=UTC)
HEAD = (
    "#12 Crash on start\nRepository: acme/widgets\nState: open · Labels: bug, ui\n"
    "Author: Ana Ruiz\nOpened: 2025-03-04"
)


def _comment(n: int, body: str, author: str = "ben", **fields) -> IssueComment:
    values = dict(
        author=author,
        author_id=f"id-{author}",
        non_human=author.endswith("[bot]"),
        created_at=OPENED + timedelta(minutes=n),
        url=f"https://example.com/acme/widgets/issues/12#comment-{n}",
        body=body,
        hidden=False,
    )
    return IssueComment(**(values | fields))


def _record(body: str = "It crashes.", comments: tuple[IssueComment, ...] = (), **fields):
    values = dict(
        number="#12",
        title="Crash on start",
        url="https://example.com/acme/widgets/issues/12",
        container_label="Repository",
        container="acme/widgets",
        state="open",
        labels=("bug", "ui"),
        author="Ana Ruiz",
        author_id="id-ana",
        author_non_human=False,
        opened_at=OPENED,
        body=body,
        comments=comments,
    )
    return IssueRecord(**(values | fields))


def _compose(record: IssueRecord, ignore: IgnoreLists | None = None, **options):
    composed = compose_issue(record, ignore or IgnoreLists(), **options)
    assert composed is not None
    return composed


def test_five_head_lines_name_the_issue_its_place_state_author_and_day():
    composed = _compose(_record())
    assert composed.text == HEAD + "\n\nIt crashes."
    team = _record(
        number="ENG-12",
        container_label="Team",
        container="acme/ENG",
        state="closed (completed)",
        labels=(),
        body="",
        extra_head=(("Priority", "High"), ("Project", "Launch")),
    )
    assert _compose(team).text == (
        "ENG-12 Crash on start\nTeam: acme/ENG\nState: closed (completed)\n"
        "Author: Ana Ruiz\nOpened: 2025-03-04\nPriority: High\nProject: Launch"
    )
    # An author the tracker does not name, and no body: the head alone.
    assert _compose(_record(body="", author="", author_id="")).text == HEAD.replace(
        "Ana Ruiz", "unknown"
    )


def test_hygiene_removes_comments_and_images_outside_code_and_nothing_inside():
    fenced = "<!-- a prompt -->\n![a diagram](https://example.com/d.png)\n![Image](u)"
    text = 'Before <!-- a prompt --> after\n![a diagram](https://example.com/d.png "t")\n'
    text += f"![Image](https://example.com/i.png)\nend\n```\n{fenced}\n```"
    assert clean_markdown(text) == f"Before  after\na diagram\nend\n```\n{fenced}\n```"
    # A comment over several lines, an empty alt, a reference image, and `<img>` tags.
    assert clean_markdown("a\n<!--\nfill in:\n\n-->\nb") == "a\nb"
    assert clean_markdown("![](u) ![ IMAGE ][ref] ![chart][ref]") == "  chart"
    tags = '<img src="a.png" alt="Diagram"> <img src=b.png>\n<IMG alt=\'image\' src=c.png>'
    assert clean_markdown(tags) == "Diagram "
    # A tilde fence closes on a longer run of its own character only.
    assert (
        clean_markdown("~~~py\n<!-- x -->\n```\n~~~~\n<!-- y -->") == "~~~py\n<!-- x -->\n```\n~~~~"
    )


def test_code_is_left_as_it_is():
    # A fence that never closes stops the hygiene for the rest of the text.
    unclosed = "<!-- gone -->\nkept\n```\n<!-- x -->\n![Image](u)"
    assert clean_markdown(unclosed) == "kept\n```\n<!-- x -->\n![Image](u)"
    # Indented code after a blank line, and the code that follows it.
    indented = "para\n\n    <!-- x -->\n    ![Image](u)\n\tmore\n<!-- y -->"
    assert clean_markdown(indented) == "para\n\n    <!-- x -->\n    ![Image](u)\n\tmore"
    # A nested list item is indented under its parent, not code.
    assert clean_markdown("- item\n    - nested <!-- x -->") == "- item\n    - nested "
    # An inline code span, and one whose backticks wait for a run as long in the paragraph.
    assert clean_markdown("use `<!-- x -->` here") == "use `<!-- x -->` here"
    assert clean_markdown("``a ` <!-- x --> ``") == "``a ` <!-- x --> ``"
    stray = "It`s broken <!-- x -->\n\nRun `<!-- y -->` now"
    assert clean_markdown(stray) == "It`s broken \n\nRun `<!-- y -->` now"
    # A run of backticks with a backtick in its info string is a code span, not a fence.
    assert clean_markdown("```js```\n<!-- x -->") == "```js```"


def test_hygiene_keeps_every_other_character_byte_for_byte():
    text = (
        "Zoë and José wrote 日本語のテキスト.\r\n"
        "  The map is Array<String> & Map<K, V>, not <img>.  \n"
        "\n"
        "    def f(x):  # four spaces\n"
        "        return x\n"
        "\n"
        "Trailing spaces stay.   "
    )
    assert clean_markdown(text) == text.replace("not <img>.", "not .")
    composed = _compose(_record(body=text, author="Zoë", comments=(_comment(1, text),)))
    body_turn, comment_turn = composed.turns
    cleaned = clean_markdown(text)
    assert composed.text[body_turn.char_start : body_turn.char_end] == cleaned
    assert composed.text[comment_turn.char_end - len(cleaned) : comment_turn.char_end] == cleaned
    assert "Author: Zoë" in composed.text
    # A line emptied by a removal leaves with its line break; a blank line of the text stays.
    assert clean_markdown("a\n\n<!-- x -->\n\nb") == "a\n\n\nb"


def test_each_comment_is_a_turn_oldest_first_and_cites_its_own_link():
    comments = (
        _comment(3, "third", author="Ana Ruiz", author_id="id-ana"),
        _comment(1, "first"),
        _comment(2, "fixed in the next build", author="ci[bot]"),
    )
    composed = _compose(_record(comments=comments))
    assert composed.text == (
        HEAD + "\n\nIt crashes.\n\n"
        "ben commented at 2025-03-04T09:31:00Z:\nfirst\n\n"
        "ci[bot] commented at 2025-03-04T09:32:00Z:\nfixed in the next build\n\n"
        "Ana Ruiz commented at 2025-03-04T09:33:00Z:\nthird"
    )
    turns = composed.turns
    assert [t.turn_id for t in turns] == [1, 2, 3, 4]
    assert all(a.char_end < b.char_start for a, b in zip(turns, turns[1:], strict=False))
    assert composed.text[turns[0].char_start : turns[0].char_end] == "It crashes."
    assert composed.text[turns[1].char_start : turns[1].char_end] == (
        "ben commented at 2025-03-04T09:31:00Z:\nfirst"
    )
    assert [t.permalink for t in turns] == [
        "https://example.com/acme/widgets/issues/12",
        *(f"https://example.com/acme/widgets/issues/12#comment-{n}" for n in (1, 2, 3)),
    ]
    assert [t.said_at for t in turns] == [OPENED + timedelta(minutes=n) for n in range(4)]
    assert [t.author_kind for t in turns] == ["person", "person", "bot", "person"]
    # One participant per author, keyed by the tracker's id, the issue's author first.
    assert composed.participants == (
        Participant("Ana Ruiz", "", "id-ana"),
        Participant("ben", "", "id-ben"),
        Participant("ci[bot]", "", "id-ci[bot]", non_human=True),
    )
    assert [t.speaker_ref for t in turns] == [0, 1, 2, 0]
    assert (composed.cut_comments, dict(composed.dropped)) == (
        0,
        {"ignored_author": 0, "hidden": 0, "empty": 0},
    )


def test_hidden_empty_and_ignored_comments_are_left_out_and_counted():
    comments = (
        _comment(1, "spam that was hidden", hidden=True),
        _comment(2, "<!-- the template's prompt -->\n![image](u)"),
        _comment(3, "an automated notice", author="ci[bot]"),
        _comment(4, "an answer"),
    )
    composed = _compose(
        _record(comments=comments), IgnoreLists(comment_authors=frozenset({"ci[bot]"}))
    )
    assert composed.text == (
        HEAD + "\n\nIt crashes.\n\nben commented at 2025-03-04T09:34:00Z:\nan answer"
    )
    assert dict(composed.dropped) == {"ignored_author": 1, "hidden": 1, "empty": 1}
    assert "ci[bot]" not in [p.name for p in composed.participants]
    # An ignored comment author keeps the issues it opened.
    by_bot = _record(author="ci[bot]", author_id="id-ci", author_non_human=True)
    assert (
        _compose(by_bot, IgnoreLists(comment_authors=frozenset({"ci[bot]"}))).turns[0].author_kind
        == "bot"
    )


def test_an_ignored_issue_author_or_label_composes_no_document():
    assert compose_issue(_record(), IgnoreLists(issue_authors=frozenset({"Ana Ruiz"}))) is None
    assert compose_issue(_record(), IgnoreLists(labels=frozenset({"ui"}))) is None
    # Matched whole and in the stored case.
    assert compose_issue(_record(), IgnoreLists(labels=frozenset({"UI", "u"}))) is not None
    assert compose_issue(_record(), IgnoreLists(comment_authors=frozenset({"Ana Ruiz"})))


def test_the_size_bound_keeps_the_newest_comments_and_counts_the_rest():
    comments = tuple(_comment(n, f"reply {n} " + "x" * 90) for n in range(1, 11))
    whole = _compose(_record(comments=comments))
    bound = len(whole.text.encode()) - 150
    composed = _compose(_record(comments=comments), max_bytes=bound)
    assert len(composed.text.encode()) <= bound
    assert composed.cut_comments == 2
    assert composed.text.startswith(
        HEAD + "\n\nIt crashes.\n\n2 earlier comments are not included."
    )
    assert "reply 2 " not in composed.text and "reply 3 " in composed.text
    # Turns are counted after the cut: the body, then the eight comments kept.
    assert len(composed.turns) == 9
    assert composed.text[composed.turns[1].char_start :].startswith(
        "ben commented at 2025-03-04T09:33"
    )
    assert dict(composed.dropped) == {"ignored_author": 0, "hidden": 0, "empty": 0}


def test_a_head_and_body_past_the_bound_with_no_comment_count_nothing_left_out():
    hidden = _comment(1, "spam", hidden=True)
    for comments in ((), (hidden,)):
        composed = _compose(_record(comments=comments), max_bytes=10)
        assert composed.text == HEAD + "\n\nIt crashes."
        assert composed.cut_comments == 0
        assert "not included" not in composed.text


def test_a_hit_in_a_comment_cites_that_comments_turn():
    comments = (
        _comment(1, "first"),
        _comment(2, "the stack trace points at the loader", author="cy"),
    )
    composed = _compose(_record(comments=comments))
    turn_map = composed.turn_map(topic="Crash on start", item_time=OPENED + timedelta(hours=1))
    assert (turn_map.kind, turn_map.item_type, turn_map.time_precision) == (
        "chat",
        "issue_thread",
        "turn",
    )
    lo = composed.text.index("stack trace")
    span = CitedSpan(
        namespace="team",
        source_uri="github://acme/widgets/issues/12",
        revision=1,
        doc_start=lo,
        doc_end=lo + len("stack trace"),
        narrow=None,
        base=0,
        limit=None,
        kind=discussion_kind({"source_item_type": "issue_thread"}),
        title="Crash on start",
        source_link=None,
        item_time=None,
        link_source=None,
    )
    hit = discussion_hits.hit_discussion(turn_map, span, all_turns=False, link_on=True)
    assert hit.kind == "chat" and hit.speakers == ["cy"]
    (turn,) = hit.turns
    assert (turn.turn_id, turn.speaker, turn.author_kind) == (3, "cy", "person")
    assert turn.said_at == OPENED + timedelta(minutes=2)
    assert turn.permalink == "https://example.com/acme/widgets/issues/12#comment-2"
    # An issue thread's store ids are the tracker's: never a Slack id key.
    assert not any(key.startswith("slack_id:") for key in turn_map.speaker_keys())
    assert replace(turn_map, item_type="slack_thread").speaker_keys() != turn_map.speaker_keys()
