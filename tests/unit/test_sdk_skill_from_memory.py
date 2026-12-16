"""`loom skill save --from-memory`, against the handlers.

The command asks the server for the draft (`skill.check` with `from_memories`) and
saves the text it answers. These tests fail when the command writes text of its own,
when the evidence it saves is not the ids the server answered, when a run without
`--apply` saves, when a refused memory or a failed read is followed by a save, when
`expected_revision` is filled from a read, when the save does not declare the text as
derived, when the printed command would not run in a shell, when the plain check of
a server one release behind is saved as a draft, or when what the server could not read
for the answer the command prints is not printed on standard error.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_skill_from_memory

from server.identity.api.models_skills import SkillCheckInput, SkillGetInput, SkillSaveInput
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check, handle_skill_get
from tests.unit.principals import acting_as
from tests.unit.skill_cli_server import ALICE, HANDLERS, Server, wired

DESCRIPTION = "Deploys: what to check before and after"
PROCEDURE = "1. Freeze the queue.\n2. Tag the build.\n3. Watch the canary.\n"
RULES = {
    "rule/no-friday-deploys": "No deploy starts after noon on a Friday.",
    "rule/rollback": {"steps": ["stop the rollout", "restore the last tag"], "max_minutes": 15},
}
KEYS = ["deploy/procedure", *RULES]
OWNED = (
    "The draft's text is a copy that team owns. Erasing a memory it was built from blocks "
    "the draft until it is saved again, and does not change the text.\n"
)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Server:
    return wired(monkeypatch, tmp_path)


def _three(server: Server) -> list[str]:
    """A stored procedure and two rules of `team`; their ids."""
    values = {"deploy/procedure": PROCEDURE, **RULES}
    return [server.store.remember("team", key, value) for key, value in values.items()]


def _save(*flags: str, keys: list[str] | None = None, description: str = DESCRIPTION) -> int:
    named = [part for key in keys or KEYS for part in ("--from-memory", f"team/{key}")]
    labels = ["--namespace", "team", "--name", "deploy-rules", "--description", description]
    return cli.main(["skill", "save", *named, *labels, *flags])


def test_from_memory_names_the_id_of_the_row_it_read(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the evidence holds a key or another row's id, or if the text printed is
    not the text the server built."""
    ids = _three(server)
    assert _save() == 0
    out = capsys.readouterr().out
    assert out.startswith(
        "SKILL.md, built from 3 memories:\n---\nname: deploy-rules\n"
        'description: "Deploys: what to check before and after"\n---\n\n'
        "## deploy/procedure\n\n1. Freeze the queue.\n"
    )
    assert (
        "evidence:\n"
        f"  memory team {ids[0]}  (deploy/procedure)\n"
        f"  memory team {ids[1]}  (rule/no-friday-deploys)\n"
        f"  memory team {ids[2]}  (rule/rollback)\n"
    ) in out
    assert "ok: the package rules pass (1 files, " in out


def test_from_memory_splits_at_the_first_slash(server: Server) -> None:
    server.store.remember("team", "service/billing/limits", "Cap at ten.")
    assert _save(keys=["service/billing/limits"]) == 0
    sent = server.calls[0][1]
    assert sent["from_memories"] == [{"namespace": "team", "key": "service/billing/limits"}]


def test_from_memory_asks_the_server_for_the_text(server: Server) -> None:
    """Fails if the command sends files of its own, or reads a memory itself."""
    _three(server)
    assert _save() == 0
    op, sent = server.calls[0]
    assert op == "skill.check" and sent["files"] == []
    assert (sent["name"], sent["description"]) == ("deploy-rules", DESCRIPTION)
    assert server.ops() == ["skill.check", "skill.list"]


def test_from_memory_without_apply_saves_nothing(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _three(server)
    assert _save() == 0
    assert "skill.save" not in server.ops() and server.store.rows == []
    assert "next revision: 1 (a new skill)\nreplaces: nothing\n" in capsys.readouterr().out


def test_the_plan_says_the_text_is_the_namespaces_copy(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _three(server)
    assert _save() == 0
    out = capsys.readouterr().out
    assert OWNED + "nothing was saved. To save this draft:\n  loom skill save " in out


def test_the_printed_command_quotes_its_values(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A description with a quote and a space: the printed line, split as a shell splits
    it, is the invocation that saves the draft."""
    _three(server)
    said = "It's read before a deploy"
    server.store.runs.add(("team", "r 1"))
    assert _save("--note", "first cut", "--evidence", "run:team:r 1", description=said) == 0
    printed = capsys.readouterr().out.splitlines()[-1]
    named = [part for key in KEYS for part in ("--from-memory", f"team/{key}")]
    labels = ["--namespace", "team", "--name", "deploy-rules", "--description", said]
    assert shlex.split(printed) == [
        *("loom", "skill", "save"),
        *named,
        *labels,
        *("--note", "first cut", "--evidence", "run:team:r 1", "--apply"),
    ]
    assert cli.main(shlex.split(printed)[1:]) == 0
    assert [r["revision"] for r in server.store.rows] == [1]


def test_the_printed_command_ends_with_the_session_options(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command a plan prints leaves out the `--org` and `--server` the plan
    was read with: run as printed, it would save the draft on the default profile's
    server, under the org of its token."""
    _three(server)
    session = ["--org", "dev", "--server", "http://example.invalid"]
    assert _save(*session) == 0
    printed = capsys.readouterr().out.splitlines()[-1]
    assert printed.endswith(" --apply --org dev --server http://example.invalid")
    parser = cli.build_parser()
    again = parser.parse_args(shlex.split(printed)[1:])
    assert (again.org, again.server, again.apply) == ("dev", "http://example.invalid", True)


def test_the_plan_command_keeps_a_line_feed_and_a_tab_of_the_note(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the plan prints a line feed or a tab of `--note` or `--description` as
    its escape inside the quoted word: a shell sends the escape, and the save run as
    printed stores another note than the one planned. Fails too when another character
    that is not printable reaches the terminal."""
    _three(server)
    note, said = "line one\n\tline two", "Read before\na deploy"
    assert _save("--note", note, description=said) == 0
    printed = capsys.readouterr().out.partition("To save this draft:\n")[2].strip()
    again = cli.build_parser().parse_args(shlex.split(printed)[1:])
    assert (again.note, again.description) == (note, said)
    again.note = "one\x1b[2J"
    assert "--note 'one\\x1b[2J' --apply" in cli_skill_from_memory.render_plan(again, {}, "")


def test_the_printed_command_names_the_revision_it_replaces(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _three(server)
    assert _save("--apply", keys=KEYS[:1]) == 0
    capsys.readouterr()
    assert _save() == 0
    out = capsys.readouterr().out
    assert "next revision: 2\n" in out
    # The revision held cites one memory and the save would cite three.
    assert "Revision 1 cites 1 entry; this save cites 3.\n" in out
    assert out.endswith("--apply --expected-revision 1\n")


def test_apply_sends_the_evidence_and_the_derived_class(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `expected_revision` is filled from a read: the skill holds revision 1,
    and a second save without the flag sends 0 and conflicts."""
    ids = _three(server)
    server.store.runs.add(("team", "run-1"))
    assert _save("--apply", "--note", "first cut", "--evidence", "run:team:run-1") == 0
    assert capsys.readouterr().out.startswith("saved team/deploy-rules revision 1 as a draft")
    assert server.ops() == ["skill.check", "skill.save"]
    sent = server.calls[1][1]
    (file,) = sent["files"]
    assert file["path"] == "SKILL.md" and file["text"].startswith("---\nname: deploy-rules\n")
    assert sent["evidence"] == [
        *({"kind": "memory", "namespace": "team", "id": id} for id in ids),
        {"kind": "run", "namespace": "team", "id": "run-1"},
    ]
    assert (sent["source_class"], sent["note"], sent["expected_revision"]) == (
        "derived",
        "first cut",
        0,
    )
    assert server.store.rows[0]["source_class"] == "derived"
    server.calls.clear()
    assert _save("--apply", keys=KEYS[:1]) == 1
    assert server.calls[1][1]["expected_revision"] == 0
    assert "conflict: team/deploy-rules is at revision 1" in capsys.readouterr().out
    assert len(server.store.rows) == 1


@pytest.mark.parametrize(
    ("row", "said"),
    [
        ({"user_id": "u-17"}, "team/rule/rollback is filed under a user: a skill's text"),
        ({"sensitivity": "high"}, "team/rule/rollback is labelled high: a skill draft does"),
    ],
    ids=["a_users_own_memory", "a_memory_labelled_high"],
)
@pytest.mark.parametrize("flags", [(), ("--apply",)], ids=["plan", "apply"])
def test_from_memory_refuses(
    server: Server,
    capsys: pytest.CaptureFixture[str],
    row: dict[str, str],
    said: str,
    flags: tuple[str, ...],
) -> None:
    """Fails if `skill.save` is called or the exit code is 0."""
    _three(server)
    server.store.remember("team", "rule/rollback", "Held.", **row)
    assert _save(*flags) == 1
    streams = capsys.readouterr()
    assert streams.err.startswith(said) and streams.out == ""
    assert streams.err.endswith("loom skill save: no draft was built; nothing was saved\n")
    assert server.ops() == ["skill.check"] and server.store.rows == []


def test_an_unreadable_and_a_missing_memory_print_the_same_line(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`private` holds the key and the caller cannot read the namespace."""
    server.store.remember("private", "plan", "Not this caller's.")
    named = ["--from-memory", "private/plan", "--from-memory", "team/plan"]
    labels = ["--namespace", "team", "--name", "n", "--description", "d", "--apply"]
    assert cli.main(["skill", "save", *named, *labels]) == 1
    assert capsys.readouterr().err == (
        "no memory private/plan that this token reads\n"
        "no memory team/plan that this token reads\n"
        "loom skill save: no draft was built; nothing was saved\n"
    )
    assert server.ops() == ["skill.check"]


def test_from_memory_stops_when_one_memory_is_missing(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second of three memories does not exist. Fails if a draft is saved or the
    line does not name the key."""
    _three(server)
    del server.store.memory_rows[("team", "rule/no-friday-deploys")]
    assert _save("--apply") == 1
    assert (
        "no memory team/rule/no-friday-deploys that this token reads\n" in capsys.readouterr().err
    )
    assert server.ops() == ["skill.check"] and server.store.rows == []


@pytest.mark.parametrize("flags", [(), ("--apply",)], ids=["plan", "apply"])
def test_a_failed_read_saves_nothing(
    server: Server, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    """The server answers 503 to the render. Fails if `skill.save` is called or the
    command exits 0."""
    _three(server)
    server.fails["skill.check"] = 503
    assert _save(*flags) == 1
    assert "BACKEND_UNAVAILABLE" in capsys.readouterr().err
    assert "skill.save" not in server.ops() and server.store.rows == []


def test_fifty_memories_make_one_read_and_one_save(server: Server) -> None:
    """Fails if a namespace's memories are read more than once, or the save is sent more
    than once."""
    keys = [f"rule/{n:02}" for n in range(50)]
    ids = [server.store.remember("team", key, f"Rule {n}.") for n, key in enumerate(keys)]
    assert _save("--apply", keys=keys) == 0
    assert server.ops() == ["skill.check", "skill.save"]
    assert server.store.keys_asked == [("team", keys)]
    assert [e["id"] for e in server.calls[1][1]["evidence"]] == ids
    assert len(server.store.rows) == 1


def test_json_prints_the_text_the_evidence_the_check_and_what_is_replaced(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = _three(server)
    assert _save("--json") == 0
    plan = json.loads(capsys.readouterr().out)
    assert sorted(plan) == ["check", "evidence", "replaces", "text"]
    assert plan["text"].startswith("---\nname: deploy-rules\n") and plan["replaces"] is None
    assert [e["id"] for e in plan["evidence"]] == ids
    assert plan["check"]["ok"] is True and "draft" not in plan["check"]


def test_json_names_the_evidence_count_of_the_revision_replaced(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """As the plan of a folder's save does: the revision held cites one memory."""
    _three(server)
    assert _save("--apply", keys=KEYS[:1]) == 0
    capsys.readouterr()
    assert _save("--json") == 0
    replaces = json.loads(capsys.readouterr().out)["replaces"]
    assert (replaces["revision"], replaces["next"], replaces["evidence_count"]) == (1, 2, 1)


class _Noted:
    """An answer with a key its model does not hold, as the wire carries it."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def model_dump_json(self) -> str:
        return json.dumps(self.body)


@pytest.mark.parametrize("flags", [(), ("--apply",)], ids=["plan", "apply"])
def test_a_server_that_ignores_from_memories_saves_nothing(
    server: Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, ...],
) -> None:
    """A server one release behind checks the empty folder and names the field in
    `ignored_args`. Fails if the command saves that answer or exits 0."""
    _three(server)

    async def behind(input: SkillCheckInput) -> Any:
        plain = SkillCheckInput(org=input.org, namespace=input.namespace, files=[])
        checked = await handle_skill_check(plain)
        dropped = ["from_memories", "name", "description"]
        return _Noted(checked.model_dump(exclude={"draft", "evidence"}) | {"ignored_args": dropped})

    monkeypatch.setitem(HANDLERS, "skill.check", (SkillCheckInput, behind))
    assert _save(*flags) == 2
    streams = capsys.readouterr()
    assert streams.err == "loom skill save: this server does not render drafts yet\n"
    assert streams.out == "" and server.ops() == ["skill.check"] and server.store.rows == []


def test_a_from_memory_plan_and_save_print_the_notes_of_the_answer_they_print(
    server: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if what the render of a plan could not read is not printed on standard
    error, changes the text or is printed with `--json`, or if a save prints the notes
    of the render in place of its own answer's."""
    _three(server)
    assert _save() == 0
    plain = capsys.readouterr()
    assert plain.err == ""

    async def partial_check(input: SkillCheckInput) -> Any:
        checked = await handle_skill_check(input)
        return _Noted(checked.model_dump(mode="json") | {"degraded": ["check: partial"]})

    monkeypatch.setitem(HANDLERS, "skill.check", (SkillCheckInput, partial_check))
    assert _save() == 0
    plan = capsys.readouterr()
    assert (plan.out, plan.err) == (plain.out, "degraded: check: partial\n")
    assert _save("--json") == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    assert json.loads(printed.out)["check"]["degraded"] == ["check: partial"]

    async def partial_save(input: SkillSaveInput) -> Any:
        saved = await handle_skill_save(input)
        return _Noted(saved.model_dump(mode="json") | {"degraded": ["save: partial"]})

    monkeypatch.setitem(HANDLERS, "skill.save", (SkillSaveInput, partial_save))
    assert _save("--apply") == 0
    saved = capsys.readouterr()
    assert saved.out.startswith("saved team/deploy-rules revision 1 as a draft")
    # The save's answer is the one printed: the render's note is not repeated.
    assert saved.err == "degraded: save: partial\n"


@pytest.mark.parametrize("missing", ["skill.check", "skill.save"])
def test_a_server_without_an_op_the_draft_needs_exits_2(
    server: Server, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    _three(server)
    server.serves.discard(missing)
    assert _save("--apply") == 2
    assert f"loom skill save: this server does not serve {missing}" in capsys.readouterr().err
    assert server.store.rows == []


def test_a_procedure_and_two_rules_become_one_draft(server: Server) -> None:
    """Through the handlers of `skill.save` and `skill.get`: one revision in state
    `draft` whose text holds the three values and whose stored evidence names the three
    ids."""
    ids = _three(server)
    assert _save("--apply") == 0
    (row,) = server.store.rows
    assert json.loads(row["origin"])["evidence"] == [
        {"kind": "memory", "namespace": "team", "id": id} for id in ids
    ]
    asked = {"org": "dev", "namespace": "team", "name": "deploy-rules", "revision": 1}
    asked["include_evidence"] = True
    with acting_as(ALICE):
        got = asyncio.run(handle_skill_get(SkillGetInput(**asked)))
    assert (got.revision, got.revision_state) == (1, "draft")
    text = got.unserved_content
    assert PROCEDURE in text and RULES["rule/no-friday-deploys"] in text
    assert '"steps": [\n    "stop the rollout",\n    "restore the last tag"\n  ]' in text
    assert [(e.id, e.available) for e in got.evidence] == [(id, True) for id in ids]
