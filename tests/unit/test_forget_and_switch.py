"""A correction keeps the new truth.

"Forget X, it's Y now" must keep Y: the write step must not drop every fact
whose key a forget request named or whose words its clause matched, since the
extractor's own shapes put Y exactly there. Each end-to-end case below is an
extractor output observed on a real model (bench/forget_switch_eval.py).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.handlers as memory_handlers
import server.memory.app.pipeline as mp
import server.memory.store as memory_store
from server.core.errors import PreconditionFailedError
from server.memory.app import bulk_set as bulk_set_mod
from server.memory.app import pipeline_state as pipeline_state
from server.memory.domain import extracted_facts as extracted
from server.memory.domain import forget_requests as forget


class _Out:
    tombstoned = True
    version = 1


async def _write(
    monkeypatch: pytest.MonkeyPatch,
    user_turns: list[tuple[str, str]],
    existing: list[dict[str, str]],
    extracted: list[dict[str, Any]],
    fetched: list[list[str]] | None = None,
    states: list[Any] | None = None,
    source_class: str | None = None,
    session_id: str = "-",
    store: dict[str, Any] | None = None,
    agent: str = "a",
    revised: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """One window's write. `store` holds the rows a window wrote by key (their
    identity, class and version), read back by key under an exact identity, or under
    any with agent `*`, and removed by a delete, so a later window sees what an
    earlier one stored. A delete at a version other than the stored one is refused
    with 409, as the store refuses it; `revised` moves a row's version right after it
    is read."""
    written: dict[str, str] = {}
    deleted: list[str] = []
    rows = store if store is not None else {}

    async def _bulk(inp: Any, **_kw: Any) -> Any:
        for e in inp.entries:
            written[e.memory_key] = e.value
            rows[e.memory_key] = SimpleNamespace(
                agent=inp.agent,
                session_id=inp.session_id,
                source_class=e.source_class or "extracted",
                version=len(rows) + 1,
            )
        return type("O", (), {"written": [], "skipped_blacklisted": [], "stage_ms": {}})()

    async def _delete(inp: Any, *, expected_version: int | None = None) -> Any:
        row = rows.get(inp.memory_key)
        if expected_version is not None:
            # A delete at a version reads the key under the call's exact identity.
            exact = row is not None and (row.agent, row.session_id) == (inp.agent, inp.session_id)
            assert row is not None and (inp.agent == "*" or exact)
            if row.version != expected_version:
                raise PreconditionFailedError("the row changed since it was read")
        deleted.append(inp.memory_key)
        rows.pop(inp.memory_key, None)
        return _Out()

    async def _get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        row = rows.get(key)
        held = identity.agent == "*" or (
            row is not None and (row.agent, row.session_id) == (identity.agent, identity.session_id)
        )
        if row is None or not held:
            return None
        read = SimpleNamespace(**vars(row))
        if revised:
            row.version += 1
        return read

    async def _fetch(state: Any, requests: Any, *, limit: int = 10) -> list:
        if fetched is not None:
            fetched.append([r["value"] for r in requests])
        return []

    monkeypatch.setattr(bulk_set_mod, "handle_memory_bulk_set", _bulk)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", _delete)
    monkeypatch.setattr(memory_store, "get_by_key", _get_by_key)
    monkeypatch.setattr(mp, "_fetch_for_forget_requests", _fetch)
    state = pipeline_state.WorkflowState(
        org="dev",
        namespace="ns",
        agent=agent,
        session_id=session_id,
        messages=[{"role": r, "content": t} for r, t in user_turns],
        existing_memories=existing,
        extracted_facts=extracted,
        source_class=source_class,
    )
    await mp._step_bulk_write(state, {})
    if states is not None:
        states.append(state)
    return written, sorted(deleted)


COFFEE = {"memory_key": "user_coffee_preference", "value": "User prefers dark roast coffee."}
EDITOR = {"memory_key": "user_editor", "value": "User prefers Neovim."}
RETRIES = {
    "memory_key": "user_retries_backoff",
    "value": "User decided retries back off exponentially, capped at 30 seconds.",
}
SALARY = {"memory_key": "user_salary", "value": "User earns $120k a year."}


@pytest.mark.asyncio
async def test_a_correct_replacement_under_the_forgotten_key_is_written(monkeypatch) -> None:
    """The extractor is right (one fact, the forgotten key, linked) and the
    request read from the sentence ("the dark roast thing — I drink light
    roast now") matches it: the write keeps it, so the user loses neither."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "Forget the dark roast thing — I drink light roast now.")],
        [COFFEE],
        [
            {
                "key": "user_coffee_preference",
                "value": "User drinks light roast coffee now.",
                "linked_keys": ["user_coffee_preference"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {"user_coffee_preference": "User drinks light roast coffee now."}
    assert deleted == ["user_coffee_preference"]  # the old version retired, the new one live


@pytest.mark.asyncio
async def test_a_forget_entry_carrying_the_replacement_is_split(monkeypatch) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "forget that I prefer Neovim, I switched to VS Code")],
        [EDITOR],
        [
            {
                "key": "user_ide",
                "value": "User switched to VS Code from Neovim.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "tags": ["preference", "forget"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {"user_ide": "User switched to VS Code from Neovim."}
    assert "user_editor" in deleted


@pytest.mark.asyncio
async def test_a_linked_replacement_retires_the_row_the_request_names(monkeypatch) -> None:
    """No forget entry at all: one fact linked to the 30s row."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "forget the 30s cap, retries now cap at 60s")],
        [RETRIES],
        [
            {
                "key": "user_retries_cap",
                "linked_keys": ["user_retries_backoff"],
                "value": "User decided retries now cap at 60 seconds (was 30 seconds).",
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {
        "user_retries_cap": "User decided retries now cap at 60 seconds (was 30 seconds)."
    }
    assert deleted == ["user_retries_backoff"]


@pytest.mark.asyncio
async def test_a_pure_request_is_never_turned_into_a_fact(monkeypatch) -> None:
    """No replacement clause → nothing to keep, whatever the entry says."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "please forget my salary")],
        [SALARY],
        [
            {
                "key": "user_salary",
                "value": "User no longer wants their salary stored.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {}
    assert deleted == ["user_salary"]


FORGET_SALARY = {
    "key": "user_salary",
    "value": "User no longer wants their salary stored.",
    "forget": True,
    "linked_keys": ["user_salary"],
    "source_message_indices": [0],
}
SAID_SALARY = {
    "key": "user_salary",
    "value": "User earns $120k a year.",
    "source_message_indices": [0],
}


@pytest.mark.asyncio
async def test_an_imported_request_to_forget_retires_what_its_session_stored(monkeypatch) -> None:
    """Fails when a request to forget in an imported window leaves live the fact an
    earlier window of the same session stored: the queue replays one session's windows
    in order, so the fact was said before the request. The request is not written."""
    store: dict[str, Any] = {}
    said = [("user", "I earn $120k a year")]
    first = await _write(
        monkeypatch, said, [], [SAID_SALARY], source_class="imported", session_id="s1", store=store
    )
    assert first == ({"user_salary": "User earns $120k a year."}, [])
    turns = [("user", "please forget my salary")]
    states: list[Any] = []
    second = await _write(
        monkeypatch,
        turns,
        [SALARY],
        [dict(FORGET_SALARY)],
        states=states,
        source_class="imported",
        session_id="s1",
        store=store,
    )
    assert second == ({}, ["user_salary"]) and store == {}
    assert (states[0].forgotten, states[0].forgotten_keys) == (1, ["user_salary"])


@pytest.mark.asyncio
async def test_an_imported_request_to_forget_leaves_a_row_revised_since_its_read(
    monkeypatch,
) -> None:
    """Fails when the 409 of a delete at a version that moved since the read escapes
    and fails the extraction, or the key is counted as forgotten: the row no longer
    holds what the session stored before the request."""
    store: dict[str, Any] = {}
    said = [("user", "I earn $120k a year")]
    await _write(
        monkeypatch, said, [], [SAID_SALARY], source_class="imported", session_id="s1", store=store
    )
    states: list[Any] = []
    second = await _write(
        monkeypatch,
        [("user", "please forget my salary")],
        [SALARY],
        [dict(FORGET_SALARY)],
        states=states,
        source_class="imported",
        session_id="s1",
        store=store,
        revised=True,
    )
    assert second == ({}, []) and set(store) == {"user_salary"}
    assert (states[0].forgotten, states[0].forgotten_keys) == (0, [])


@pytest.mark.asyncio
async def test_an_imported_request_to_forget_leaves_other_sessions_rows(monkeypatch) -> None:
    """Fails when a request to forget in an imported window tombstones a row another
    session stored, or one its own session stored under another class: the import
    queues months-old turns, and that row may hold what the user said after the
    request. The request itself is still not written."""
    turns = [("user", "please forget my salary")]
    for session_id, source_class in (("s0", "imported"), ("s1", None)):
        store: dict[str, Any] = {}
        said = [("user", "I earn $120k a year")]
        await _write(
            monkeypatch,
            said,
            [],
            [SAID_SALARY],
            source_class=source_class,
            session_id=session_id,
            store=store,
        )
        imported = await _write(
            monkeypatch,
            turns,
            [SALARY],
            [dict(FORGET_SALARY)],
            source_class="imported",
            session_id="s1",
            store=store,
        )
        assert imported == ({}, []) and set(store) == {"user_salary"}
    assert await _write(monkeypatch, turns, [SALARY], [dict(FORGET_SALARY)]) == (
        {},
        ["user_salary"],
    )


@pytest.mark.asyncio
async def test_an_imported_request_to_forget_without_one_agent_retires_nothing(
    monkeypatch,
) -> None:
    """Fails when a declared request sent under agent `*` or `-` retires a row: `*`
    reads the newest row of the key under any agent and session, which may hold what
    the user said after the request, and `-` names no writer."""
    turns = [("user", "please forget my salary")]
    for writer, agent in (("b", "*"), ("-", "-")):
        store: dict[str, Any] = {}
        said = [("user", "I earn $120k a year")]
        await _write(
            monkeypatch,
            said,
            [],
            [SAID_SALARY],
            source_class="imported",
            session_id="s1",
            store=store,
            agent=writer,
        )
        imported = await _write(
            monkeypatch,
            turns,
            [SALARY],
            [dict(FORGET_SALARY)],
            source_class="imported",
            session_id="s1",
            store=store,
            agent=agent,
        )
        assert imported == ({}, []) and set(store) == {"user_salary"}


@pytest.mark.asyncio
async def test_restating_the_forgotten_value_in_the_same_turn_is_not_a_replacement(
    monkeypatch,
) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "please forget that I earn $120k, it's private")],
        [SALARY],
        [
            {
                "key": "user_salary",
                "value": "User earns $120k a year.",
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            },
            {
                "key": "user_salary_forget",
                "value": "User asked to forget their salary.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            },
        ],
    )
    assert "user_salary" not in written
    assert "user_salary" in deleted


@pytest.mark.asyncio
async def test_a_link_to_an_unrelated_row_retires_nothing(monkeypatch) -> None:
    """ "forget that, I prefer coffee" after "I prefer tea": the extractor
    folded the coffee into a forget entry linked to the dark-roast row."""
    written, deleted = await _write(
        monkeypatch,
        [
            ("user", "I prefer tea in the morning"),
            ("assistant", "Noted."),
            ("user", "forget that, I prefer coffee in the morning"),
        ],
        [COFFEE],
        [
            {
                "key": "user_morning_preference",
                "value": "User prefers coffee in the morning.",
                "forget": True,
                "linked_keys": ["user_coffee_preference"],
                "source_message_indices": [2],
            }
        ],
    )
    assert written == {"user_morning_preference": "User prefers coffee in the morning."}
    assert "user_coffee_preference" not in deleted


@pytest.mark.asyncio
async def test_a_mislinked_request_does_not_retire_an_unrelated_row(monkeypatch) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "stop using emojis in your replies")],
        [EDITOR],
        [
            {
                "key": "user_emoji_forget",
                "value": "User asked the assistant to stop using emojis.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            }
        ],
    )
    assert "user_editor" not in deleted


def test_a_forget_entry_never_supersedes_the_fact_it_follows() -> None:
    facts = [
        {"key": "user_morning_drink", "value": "User prefers coffee in the morning."},
        {"key": "user_morning_drink", "value": "User asked to forget tea.", "forget": True},
    ]
    kept, dropped = extracted.keep_latest_per_key(facts)
    assert kept == facts and dropped == []
    two = [{"key": "k", "value": "a"}, {"key": "k", "value": "b"}]
    assert extracted.keep_latest_per_key(two) == ([two[1]], ["k"])


@pytest.mark.parametrize(
    "clause, head, rest",
    [
        (
            "that I prefer Neovim, I switched to VS Code",
            "that I prefer Neovim",
            "I switched to VS Code",
        ),
        (
            "the dark roast thing — I drink light roast now",
            "the dark roast thing",
            "I drink light roast now",
        ),
        ("Rust; I'm on Haskell", "Rust", "I'm on Haskell"),
        ("that I like red, green and blue", "that I like red, green and blue", ""),
        ("my salary earlier", "my salary earlier", ""),
    ],
)
def test_the_request_clause_ends_where_the_replacement_starts(clause, head, rest) -> None:
    assert forget.split_replacement(clause) == (head, rest)


def test_forget_sentences_mark_the_message_and_what_it_says_instead() -> None:
    msgs = [
        {"role": "user", "content": "I prefer tea."},
        {"role": "assistant", "content": "Please forget that I like jazz."},
        {"role": "user", "content": "forget that, I prefer coffee in the morning"},
        {"role": "user", "content": "please forget my salary"},
        {"role": "user", "content": "if I forget my charger, remind me"},
    ]
    assert forget.forget_sentences(msgs) == {2: "I prefer coffee in the morning", 3: ""}
    # the request list itself is unchanged: a pronoun names nothing to resolve
    assert [r["value"] for r in forget.forget_requests_from_messages(msgs)] == ["my salary"]


def test_a_message_with_two_forget_requests_keeps_its_other_sentences_once() -> None:
    # each request's replacement, then the sentences that are not requests, once
    msgs = [
        {
            "role": "user",
            "content": "forget that I like jazz. I play the drums now. "
            "forget my old address, it's 12 Elm Street now.",
        }
    ]
    assert forget.forget_sentences(msgs) == {0: "it's 12 Elm Street now. I play the drums now."}
    assert forget.forget_sentences(msgs, same_sentence=True) == {0: "it's 12 Elm Street now."}


@pytest.mark.asyncio
async def test_a_request_that_names_the_replacement_keeps_the_users_words(monkeypatch) -> None:
    """Observed: one request-shaped entry holding the replacement and no
    other fact — the new truth is kept in the user's own words."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_preference_neovim",
                "forget": True,
                "linked_keys": ["user_editor"],
                "tags": ["preference", "forget"],
                "source_message_indices": [0],
                "value": "User asked the assistant not to keep their preference for Neovim, "
                "as they are now on Emacs",
            }
        ],
    )
    assert list(written.values()) == ['User said: "I\'m on Emacs"']
    assert "user_editor" in deleted


@pytest.mark.asyncio
async def test_no_verbatim_copy_when_a_fact_already_carries_the_replacement(monkeypatch) -> None:
    written, _ = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_preference_neovim",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
                "value": "User asked the assistant not to keep their Neovim preference, now on Emacs",
            },
            {
                "key": "user_editor",
                "value": "User uses Emacs.",
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            },
        ],
    )
    assert written == {"user_editor": "User uses Emacs."}


@pytest.mark.asyncio
async def test_a_replacement_the_extractor_dropped_is_kept_in_the_users_words(monkeypatch) -> None:
    """Observed (1 run in 3): only a pure request came back — no Emacs anywhere."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_neovim_preference",
                "forget": True,
                "linked_keys": ["user_editor"],
                "value": "User asked the assistant to forget their preference for Neovim.",
                "source_message_indices": [0],
            }
        ],
    )
    assert list(written.values()) == ['User said: "I\'m on Emacs"']
    assert "user_editor" in deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn",
    [
        "forget it, let's move on",
        "please forget my salary",
        "forget my salary. Also I got a cat named Miso",
    ],
)
async def test_no_rescue_without_a_first_person_replacement_in_the_sentence(
    monkeypatch, turn
) -> None:
    written, _ = await _write(
        monkeypatch,
        [("user", turn)],
        [SALARY],
        [
            {
                "key": "user_salary_forget",
                "value": "User asked to forget their salary.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {}


@pytest.mark.asyncio
async def test_a_replacement_key_no_row_holds_is_not_reported_forgotten(monkeypatch) -> None:
    _, deleted = await _write(
        monkeypatch,
        [("user", "forget that I prefer Neovim, I switched to VS Code")],
        [EDITOR],
        [
            {
                "key": "user_ide",
                "value": "User switched to VS Code from Neovim.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            }
        ],
    )
    assert deleted == ["user_editor"]


@pytest.mark.asyncio
async def test_a_correction_past_the_forget_cap_keeps_its_replacement(monkeypatch) -> None:
    """Past the requests resolved by content, the extractor's own forget entry
    still retires the old row, and the message's replacement is still written."""
    cap = forget.MAX_FORGET_REQUESTS
    turns = [("user", "forget that I use Vim, I switched to Emacs.")]
    turns += [("user", f"forget jazz{i}.") for i in range(cap)]
    fetched: list[list[str]] = []
    states: list[Any] = []
    written, deleted = await _write(
        monkeypatch,
        turns,
        [{"memory_key": "user_editor", "value": "User uses Vim."}],
        [
            {
                "key": "user_editor_forget",
                "value": "User asked to forget that they use Vim.",
                "forget": True,
                "source_message_indices": [0],
            },
            {"key": "user_editor", "value": "User uses Emacs.", "source_message_indices": [0]},
            # restates only the older request's words: no replacement, so it goes
            {"key": "user_vim_forget", "forget": True, "source_message_indices": [0]},
            {"key": "user_vim", "value": "use Vim", "source_message_indices": [0]},
        ],
        fetched,
        states,
    )
    assert "user_vim" not in written
    assert written.get("user_editor") == "User uses Emacs."
    assert "user_editor" in deleted
    # the per-request candidate reads stop at the cap, on the latest requests
    assert len(fetched[0]) == cap and "I use Vim" not in fetched[0]
    assert states[0].forget_requests == cap  # the result counts the resolved ones


@pytest.mark.asyncio
async def test_a_repeated_forget_request_is_resolved_at_its_latest_mention(monkeypatch) -> None:
    cap = forget.MAX_FORGET_REQUESTS
    turns = ["forget my salary."] + [f"forget jazz{i}." for i in range(cap)] + ["forget my salary."]
    fetched: list[list[str]] = []
    await _write(monkeypatch, [("user", t) for t in turns], [SALARY], [], fetched)
    assert len(fetched[0]) == cap and "my salary" in fetched[0]
