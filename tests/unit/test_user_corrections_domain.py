"""The pure half of user corrections (`server.memory.domain.user_corrections`): the turns
and the served memories the corrections call is shown, what a reported correction must
hold, the rows' keys and the week math. CH-free."""

from __future__ import annotations

from datetime import date, datetime

from server.memory.domain import user_corrections as uc

ASSISTANT = {"role": "assistant", "content": "I'll run npm install."}
USER = {"role": "user", "content": "No, use pnpm, not npm."}
EXISTING = [
    {"memory_key": "package_manager", "content_sha256": "a" * 64},
    {"memory_key": "test_command", "content_sha256": "b" * 64},
]


def _item(**over: object) -> dict[str, object]:
    return {
        "turn": 1,
        "subject": "package_manager",
        "claim": "The agent used npm.",
        "instruction": "Use pnpm.",
        **over,
    }


def test_validate_keeps_a_correction_and_resolves_its_indices() -> None:
    found, drops = uc.validate([_item(contradicts=0, stated_by=1)], [ASSISTANT, USER], [], EXISTING)
    assert drops == {}
    assert found == [
        uc.Correction(
            turn=1,
            subject="package_manager",
            claim="The agent used npm.",
            instruction="Use pnpm.",
            memory_key="package_manager",
            memory_sha256="a" * 64,
            stated_key="test_command",
        )
    ]


def test_validate_drops_by_reason() -> None:
    msgs = [
        ASSISTANT,
        USER,
        {"role": "user", "content": "loom: off-record"},
        USER,
        ASSISTANT,
        {"role": "user", "content": " \n "},
    ]
    items = [
        _item(turn=0),  # an assistant turn
        _item(turn=9),  # out of range
        _item(turn=True),  # a bool is no index
        _item(turn=5),  # an empty user turn: never shown, and it gets no turn row
        _item(turn=3),  # answers a user turn, not an assistant turn
        _item(turn=2),  # a switch turn: answers the user turn before it, so no_assistant
        _item(subject="No"),
        _item(instruction="   "),
        _item(),
        _item(subject="other_subject"),  # a second item for turn 1
    ]
    found, drops = uc.validate(items, msgs, [], EXISTING)
    assert [c.turn for c in found] == [1]
    assert [i for i, _ in uc.answered_turns(msgs, [])] == [1]
    assert drops == {
        "turn": 4,
        "no_assistant_turn": 2,
        "subject": 1,
        "instruction": 1,
        "second_item": 1,
    }


def test_validate_reads_switch_turns_and_clips_text() -> None:
    msgs = [ASSISTANT, {"role": "user", "content": "  LOOM: off-record please"}]
    _, drops = uc.validate([_item()], msgs, [], EXISTING)
    assert drops == {"switch_turn": 1}
    long = "x " * 100
    (c,), _ = uc.validate(
        [_item(claim=long, instruction="Use\npnpm\tnow", subject=" Package_Manager ")],
        [ASSISTANT, USER],
        [],
        EXISTING,
    )
    assert len(c.claim) == uc.TEXT_CHARS and "\n" not in c.instruction
    assert c.instruction == "Use pnpm now" and c.subject == "package_manager"


def test_validate_drops_stray_underscores_from_the_subject() -> None:
    """A subject with doubled, leading or trailing underscores is stored and grouped as the
    same words without them; one with no word left is dropped."""
    items = [_item(subject="_package__manager_"), _item(turn=3, subject="___")]
    found, drops = uc.validate(items, [ASSISTANT, USER, ASSISTANT, USER], [], EXISTING)
    assert [c.subject for c in found] == ["package_manager"] and drops == {"subject": 1}
    assert uc.group_key("r", "", "", found[0].subject) == uc.group_key(
        "r", "", "", "manager_package"
    )


def test_validate_reads_the_first_items_and_listed_turns_reads_them_all() -> None:
    """`validate` reads at most `MAX_ITEMS` items; `listed_turns` names the turn of every
    item, whether it holds or not, and no turn for an index that is none."""
    msgs = [ASSISTANT, USER] * (uc.MAX_ITEMS + 1)
    items = [_item(turn=2 * k + 1) for k in range(uc.MAX_ITEMS + 1)]
    found, drops = uc.validate(items, msgs, [], EXISTING)
    assert [c.turn for c in found] == [2 * k + 1 for k in range(uc.MAX_ITEMS)] and not drops
    assert uc.listed_turns(items, len(msgs)) == {2 * k + 1 for k in range(uc.MAX_ITEMS + 1)}
    odd = [_item(subject="package-manager"), _item(turn=True), _item(turn=99), _item(turn="3")]
    assert uc.listed_turns(odd, len(msgs)) == {1}


def test_turn_zero_reads_last_messages() -> None:
    found, drops = uc.validate([_item(turn=0)], [USER], [ASSISTANT], EXISTING)
    assert [c.turn for c in found] == [0] and not drops
    _, drops = uc.validate([_item(turn=0)], [USER], [], EXISTING)
    assert drops == {"no_assistant_turn": 1}


def test_out_of_range_index_names_nothing() -> None:
    (c,), _ = uc.validate([_item(contradicts=5, stated_by=-1)], [ASSISTANT, USER], [], EXISTING)
    assert c.memory_key == "" and c.memory_sha256 == "" and c.stated_key == ""


def test_answered_turns_are_the_ones_a_correction_can_be() -> None:
    msgs = [
        {"role": "user", "content": "no, the other branch"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "loom: off-record"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "  "},
        {"role": "assistant", "content": "Next?"},
        {"role": "user", "content": "wrong, use make"},
        {"role": "user", "content": "and run it twice"},
    ]
    # Turn 0 answers the last prior turn only when it is the assistant's.
    assert uc.answered_turns(msgs, [ASSISTANT]) == [(0, ASSISTANT["content"]), (6, "Next?")]
    assert uc.answered_turns(msgs, [USER]) == [(6, "Next?")]
    # The assistant turn is cut to its end.
    told = "x" * (uc.CONTEXT_CHARS + 50)
    assert uc.answered_turns([{"role": "assistant", "content": told}, USER], []) == [
        (1, "…" + "x" * uc.CONTEXT_CHARS)
    ]


def test_pick_served_scores_and_breaks_ties_by_recency() -> None:
    heads = [
        ("package_manager", "Use npm for installs."),
        ("test_command", "Run the tests with make test."),
        ("unrelated", "The office closes at six."),
        ("pnpm_cache", "The pnpm store lives in ~/.pnpm."),
    ]
    order = ["test_command", "package_manager", "pnpm_cache", "unrelated"]
    said = "no, use pnpm not npm for package installs"
    # package_manager shares package, npm, installs (3), pnpm_cache shares pnpm (1).
    assert uc.pick_served(heads, order, said) == ["package_manager", "pnpm_cache"]
    tie = [("a_key", "pnpm"), ("b_key", "pnpm")]
    assert uc.pick_served(tie, ["a_key", "b_key"], "pnpm") == ["b_key", "a_key"]
    many = [(f"k{i}", "pnpm") for i in range(12)]
    assert len(uc.pick_served(many, [k for k, _ in many], "pnpm")) == uc.SERVED_HEADS
    assert uc.pick_served(heads, order, "hello") == []


def test_served_order_receipts_before_the_stash() -> None:
    # Receipts arrive newest first; the stash is first served first.
    assert uc.served_order(["s1", "both"], ["r_new", "both", "r_old"]) == [
        "r_old",
        "r_new",
        "s1",
        "both",
    ]
    receipts = [f"r{i}" for i in range(40)]
    stash = [f"s{i}" for i in range(40)]
    order = uc.served_order(stash, receipts)
    assert len(order) == 2 * uc.SERVED_READ
    assert order[0] == "r31" and order[-1] == "s39" and "s7" not in order


def test_served_since_fallbacks() -> None:
    now = datetime(2026, 11, 20, 12)
    msgs = [{"timestamp": "2026-11-18T10:00:00Z"}, {"timestamp": "2026-11-17T09:00:00Z"}, {}]
    assert uc.served_since(msgs, "2026-11-01", now) == datetime(2026, 11, 16, 9)
    assert uc.served_since([{}], "2026-11-01", now) == datetime(2026, 10, 31)
    assert uc.served_since([{}], None, now) == datetime(2026, 11, 18, 12)


def test_turn_key_fallback() -> None:
    now = datetime(2026, 11, 20, 12)
    assert uc.turn_key({"msg_id": "s-t3", "content": "x"}) == "s-t3"
    bare = {"role": "user", "content": "no, pnpm"}
    assert uc.turn_key(bare) == uc.turn_key(dict(bare)) and len(uc.turn_key(bare)) == 24
    assert uc.turn_key(bare) != uc.turn_key({**bare, "content": "no, yarn"})
    assert uc.observed_at(bare, "2026-11-02", now) == datetime(2026, 11, 2)
    assert uc.observed_at(bare, None, now) == now
    assert uc.observed_at({"timestamp": "2026-11-03T04:05:06Z"}, None, now) == datetime(
        2026, 11, 3, 4, 5, 6
    )


def test_event_id_stable_across_replays() -> None:
    one = uc.event_id("o", "n", "S-1", "s-t3", "correction")
    assert one == uc.event_id("o", "n", "S-1", "s-t3", "correction") and len(one) == 32
    assert one != uc.event_id("o", "n", "S-1", "s-t3", "turn")
    assert one != uc.event_id("o", "n", "S-2", "s-t3", "correction")


def test_group_key_prefers_stated_then_contradicted_then_subject() -> None:
    repo = "repo:abc"
    assert uc.canonical_subject("package_manager_package") == "manager_package"
    assert uc.group_key(repo, "", "", "manager_package") == uc.group_key(
        repo, "", "", "package_manager"
    )
    stated = uc.group_key(repo, "pm_rule", "package_manager", "package_manager")
    assert stated == uc.group_key(repo, "pm_rule", "", "other")
    assert uc.group_key(repo, "", "package_manager", "x_y_z") == uc.group_key(
        repo, "", "package_manager", "a_b_c"
    )
    assert uc.group_key("repo:other", "pm_rule", "", "") != stated
    assert uc.offer_id(stated) == f"uc_{stated}" and len(stated) == 16


def test_repo_tag_and_week_math() -> None:
    assert uc.repo_tag(["source:claude-code", "project:p", "repo:r"]) == "repo:r"
    assert uc.repo_tag(["project:p"]) == "project:p" and uc.repo_tag([]) == ""
    assert uc.week_start(date(2026, 11, 22)) == date(2026, 11, 16)  # a Sunday
    assert uc.week_start(date(2026, 11, 16)) == date(2026, 11, 16)
