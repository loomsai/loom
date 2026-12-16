"""`server.cli.client_state` reads the coding-agent plugin's off-the-record state as the
plugin does: the record file it names, the record format (a record it cannot read is
told apart from a missing one), the off test and the switch grammar; and an import
keeps the turns of a session that the plugin's `keptTurns` keeps, with the text the
plugin's `transcriptTurns` reads from each Claude Code row."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from server.cli import client_state as cs
from server.cli._ingest_off_record import OffView, kept_turns
from server.cli._transcript_exports import ExportTurn
from server.cli._transcripts.claude_code import parse_claude_jsonl
from server.cli._transcripts.model import _PROMPT_BLOCK_NAMES, switch_text
from tests.unit.transcript_source_fixtures import write_session_record

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "integrations" / "claude-code-plugin"
FIXTURE = PLUGIN / "tests" / "fixtures" / "session-record.json"


def test_missing_record(tmp_path: Path) -> None:
    assert cs.session_record("s1", home=tmp_path) == cs.Missing()
    write_session_record(tmp_path, "other")
    assert cs.session_record("s1", home=tmp_path) == cs.Missing()


def _symlink(path: Path) -> None:
    real = path.with_name("real.json")
    path.rename(real)
    path.symlink_to(real)


def _hardlink(path: Path) -> None:
    os.link(path, path.with_name("second.json"))


def _other_uid(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)


@pytest.mark.parametrize(
    "case",
    [
        "symlink",
        "hardlink",
        "other_uid",
        "bad_json",
        "wrong_version",
        "wrong_types",
        "dir_unreadable",
    ],
)
def test_unreadable_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Fails when a record the plugin would refuse reads as missing or as a record: the
    session must be skipped whole (fail closed), never imported."""
    path = write_session_record(tmp_path, "s1", spans=[(1, 2)])
    if case == "symlink":
        _symlink(path)
    elif case == "hardlink":
        _hardlink(path)
    elif case == "other_uid":
        _other_uid(path, monkeypatch)
    elif case == "bad_json":
        path.write_text('{"v": 1, "session":')
    elif case == "wrong_version":
        path.write_text(json.dumps({**json.loads(path.read_text()), "v": True}))
    elif case == "wrong_types":
        path.write_text(json.dumps({**json.loads(path.read_text()), "lineage": 7}))
    else:
        if os.geteuid() == 0:
            pytest.skip("root reads a folder whatever its mode")
        path.parent.chmod(0)
    try:
        got = cs.session_record("s1", home=tmp_path)
    finally:
        path.parent.chmod(0o700)
    assert isinstance(got, cs.Unreadable), got
    assert got.reason


def test_unknown_keys_are_ignored_and_closes_may_be_absent(tmp_path: Path) -> None:
    path = write_session_record(tmp_path, "s1", spans=[(5, None)], main_root="/h/acme")
    record = json.loads(path.read_text())
    del record["closes"]
    path.write_text(json.dumps({**record, "later_field": {"x": 1}}))
    assert cs.session_record("s1", home=tmp_path) == cs.SessionRecord(
        session="s1",
        ever_off=True,
        spans=((5, None),),
        client="claude-code",
        main_root="/h/acme",
    )
    for wrong in ({"closes": [[5, 3]]}, {"main_root": 3}):
        path.write_text(json.dumps({**record, **wrong}))
        assert isinstance(cs.session_record("s1", home=tmp_path), cs.Unreadable)
    path.write_text(json.dumps({**record, "closes": [[9, "ab12"]]}))
    got = cs.session_record("s1", home=tmp_path)
    assert isinstance(got, cs.SessionRecord) and got.closes == ((9, "ab12"),)


def test_fixture_record_parses(tmp_path: Path) -> None:
    """Fails when the record the plugin's own tests write does not read as one."""
    fixture = json.loads(FIXTURE.read_text())
    path = cs.session_record_path(fixture["session"], home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(FIXTURE.read_text())
    assert cs.session_record(fixture["session"], home=tmp_path) == cs.SessionRecord(
        session=fixture["session"],
        ever_off=True,
        spans=((1765000300000, 1765000900000), (1765001500000, None)),
        inherited_before_ms=1765000000000,
        client="claude-code",
        main_root="/home/u/acme",
    )


def _offhold(tmp: Path, session_id: str, spans: list[list[int | None]]) -> Path:
    """The plugin's offhold file (lib/session-lineage.mjs `holdOff`), as it writes it."""
    path = cs.offhold_path(session_id, tmp=tmp)
    body = {"v": 1, "session": session_id, "transcript": "", "spans": spans, "at_ms": 7}
    path.write_text(json.dumps(body), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


@pytest.mark.parametrize(
    "case",
    [
        "none",
        "missing_directory",
        "ever_off_and_never_off",
        "offhold",
        "offhold_of_another_user",
        "unreadable_record",
        "torn_offhold",
        "no_main_root",
        "main_root_not_a_string",
        "unknown_extra_key",
        "fixture",
    ],
)
def test_ever_off_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Fails when an import's off check could miss a session that went off the record on
    this machine, or read an unreadable one as none (it must fail closed)."""
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    tmp.mkdir()
    want: list[cs.SessionRecord] | type[cs.Unreadable] = []
    bad = Path()  # the file an Unreadable names
    if case not in ("missing_directory", "offhold_of_another_user"):
        write_session_record(home, "never", ever_off=False)
    off = cs.SessionRecord("s1", True, ((5, 9),), client="claude-code", main_root="/h/acme")
    if case == "ever_off_and_never_off":
        write_session_record(home, "s1", spans=[(5, 9)], main_root="/h/acme")
        want = [off]
    elif case == "offhold":
        _offhold(tmp, "s2", [[3, None]])
        want = [cs.SessionRecord("s2", True, ((3, None),))]
    elif case == "offhold_of_another_user":
        path = _offhold(tmp, "s2", [[3, None]])
        _other_uid(path, monkeypatch)
    elif case == "unreadable_record":
        bad = write_session_record(home, "s1", spans=[(5, 9)])
        bad.write_text('{"v": 1,')
        want = cs.Unreadable
    elif case == "torn_offhold":
        bad = _offhold(tmp, "s2", [[3, None]])
        bad.write_text('{"v": 1, "sess')
        want = cs.Unreadable
    elif case == "no_main_root":
        write_session_record(home, "s1", spans=[(5, 9)])
        want = [cs.SessionRecord("s1", True, ((5, 9),), client="claude-code")]
    elif case == "main_root_not_a_string":
        bad = write_session_record(home, "s1", spans=[(5, 9)], main_root=["/h/acme"])
        want = cs.Unreadable
    elif case == "unknown_extra_key":
        write_session_record(home, "s1", spans=[(5, 9)], main_root="/h/acme", later={"x": 1})
        want = [off]
    elif case == "fixture":
        fixture = json.loads(FIXTURE.read_text())
        cs.session_record_path(fixture["session"], home=home).write_text(FIXTURE.read_text())
        spans = ((1765000300000, 1765000900000), (1765001500000, None))
        want = [
            cs.SessionRecord(
                fixture["session"],
                True,
                spans,
                inherited_before_ms=1765000000000,
                client="claude-code",
                main_root="/home/u/acme",
            )
        ]
    got = cs.ever_off_records(home=home, tmp=tmp)
    if want is cs.Unreadable:
        # The reason names the file: the one to fix among every record.
        assert isinstance(got, cs.Unreadable) and got.reason.startswith(f"{bad.name}: "), got
    else:
        assert got == want


def test_ever_off_records_unreadable_folder(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a folder whatever its mode")
    folder = write_session_record(tmp_path, "s1", spans=[(1, 2)]).parent
    folder.chmod(0)
    try:
        got = cs.ever_off_records(home=tmp_path, tmp=tmp_path)
    finally:
        folder.chmod(0o700)
    assert isinstance(got, cs.Unreadable) and "EACCES" in got.reason, got


def test_record_path_matches_the_plugin_layout() -> None:
    """The same file name the plugin's durable-state test pins for the fixture's
    mixed-case session id: the first 12 hex of sha1 of the lowercased id."""
    sid = json.loads(FIXTURE.read_text())["session"]
    want = Path("/h") / ".loom" / "state" / "sessions" / "e8de08be81ea.json"
    assert cs.session_record_path(sid, home=Path("/h")) == want
    assert cs.session_record_path(sid.lower(), home=Path("/h")) == want
    hold = Path("/t") / "loom-offhold-e8de08be81ea.hold.json"
    assert cs.offhold_path(sid, tmp=Path("/t")) == hold


def _plugin(script: str, stdin: str, home: Path) -> Any:
    """What a module script run by node against the plugin's lib prints, as JSON; no
    LOOM_* or CLAUDE_* settings and an empty HOME, so it reads nothing of this machine."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "CLAUDE_"))}
    env["HOME"] = str(home)
    out = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        check=True,
        env=env,
        timeout=60,
    ).stdout
    return json.loads(out)


def _lib(module: str) -> str:
    return json.dumps((PLUGIN / "lib" / module).as_uri())


def _record_variants(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """The plugin's own record with each key it requires left out, with `closes` left
    out, and with a key it does not know."""
    whole = json.loads(write_session_record(tmp_path, "s1", spans=[(5, None)]).read_text())
    variants = {
        f"without {k}": {key: v for key, v in whole.items() if key != k} for k in whole if k != "v"
    }
    return {"whole": whole, **variants, "with a later key": {**whole, "main_root": "/w"}}


def test_record_readability_agrees_with_the_plugin(tmp_path: Path) -> None:
    """Fails when the plugin's `readDurable` and `session_record` disagree on whether a
    record is readable: a record the plugin cannot read keeps its session off there, so
    an import that reads it would send turns the plugin never would (a missing
    `inherited_before_ms` would send copied fork history)."""
    variants = _record_variants(tmp_path / "make")
    path = cs.session_record_path("s1", home=tmp_path)
    path.parent.mkdir(parents=True, mode=0o700)
    ours: dict[str, bool] = {}
    for name, record in variants.items():
        path.write_text(json.dumps(record))
        ours[name] = isinstance(cs.session_record("s1", home=tmp_path), cs.SessionRecord)
    script = (
        f"import {{ readDurable }} from {_lib('durable-state.mjs')};"
        "import { readFileSync, writeFileSync } from 'node:fs';"
        "const [file, variants] = JSON.parse(readFileSync(0, 'utf8'));"
        "const out = {};"
        "for (const [name, record] of Object.entries(variants)) {"
        " writeFileSync(file, JSON.stringify(record));"
        " out[name] = readDurable(file).state === 'ok'; }"
        "console.log(JSON.stringify(out));"
    )
    plugin = _plugin(script, json.dumps([str(path), variants]), tmp_path)
    assert plugin == ours
    readable = {name for name, ok in ours.items() if ok}
    assert readable == {"whole", "without closes", "with a later key"}


def test_state_paths_match_the_plugin(tmp_path: Path) -> None:
    """Fails when the plugin names a session's record or its offhold file otherwise."""
    sid = json.loads(FIXTURE.read_text())["session"]
    script = (
        f"import {{ durablePath }} from {_lib('durable-state.mjs')};"
        f"import {{ offholdPath }} from {_lib('session-lineage.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "const [sid, tmp] = JSON.parse(readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify([durablePath('sessions', sid), offholdPath(sid, { tmp })]));"
    )
    record, hold = _plugin(script, json.dumps([sid, "/t"]), tmp_path)
    assert Path(record) == cs.session_record_path(sid, home=tmp_path)
    assert Path(hold) == cs.offhold_path(sid, tmp=Path("/t"))


def test_home_follows_the_plugin_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`HOME` names the root, as the plugin's `env.HOME || os.homedir()`: a record under
    another folder than `Path.home()` is the one read."""
    from server.cli import shell

    elsewhere = tmp_path / "elsewhere"
    write_session_record(elsewhere, "s1", spans=[(1, 2)])
    monkeypatch.setenv("HOME", str(elsewhere))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "os-home"))
    got = cs.session_record("s1", home=shell._home())
    assert isinstance(got, cs.SessionRecord) and got.spans == ((1, 2),)


def test_off_at_spans_open_end_and_inherited() -> None:
    rec = cs.SessionRecord("s", ever_off=True, spans=((100, 200), (500, None)))
    assert [cs.off_at(rec, ms) for ms in (99, 100, 199, 200, 499, 500, 10**13)] == [
        False,
        True,
        True,
        False,
        False,
        True,
        True,
    ]
    # an unknown time is off in a session that ever went off, or holds copied history
    assert cs.off_at(rec, None) is True
    assert cs.off_at(cs.SessionRecord("s", ever_off=False, spans=()), None) is False
    forked = cs.SessionRecord("s", ever_off=False, spans=(), inherited_before_ms=1000)
    assert cs.off_at(forked, None) is True
    assert cs.off_at(forked, 999) is True
    assert cs.off_at(forked, 1000) is False


SWITCH_CASES = [
    ("loom: off-record", ("off-record", "")),
    ("LOOM: Off The Record", ("off-record", "")),
    ("loom:off-record", ("off-record", "")),
    ("  loom :  off record", ("off-record", "")),
    ("Loom: OFF-RECORD", ("off-record", "")),
    ("loom: off", ("off-record", "")),
    ("\n\nloom: on the record", ("on-record", "")),
    ("loom: no recall", ("no-recall", "")),
    ("loom: HELP", ("help", "")),
    ("loom: no-recall fix the bug", ("no-recall", "fix the bug")),
    ("loom: off-record\nfix the bug\nnow", ("off-record", "fix the bug\nnow")),
    ("loom: off the record\n\nfix it", ("off-record", "fix it")),
    ("loom: on-record\r\nback\r\nhere", ("on-record", "back\nhere")),
    ("/loom-switch off-record", ("off-record", "")),
    ("$loom-switch on", ("on-record", "")),
    ("/loom:loom-switch", ("help", "")),
    ("loom: Node.js 18+ is required", None),
    ("looming: off", None),
    ("the loom: off-record switch", None),
    ("<task-notification>\nloom: off-record", None),
    ("loom: offrecrd", ("refused", "")),
    ("loom: offrecrd\nfix it", ("refused", "fix it")),
    ("loom: of-record keep this", ("refused", "")),
    ("loom: no-recal why does it fail\nmore", ("refused", "more")),
    ("loom: of course it fails", ("refused", "")),
    ("loom: fof keep this", ("refused", "")),  # a transposition is one edit
    ("loom: hlep", ("refused", "")),
    ("loom: of-record,keep this", ("refused", "")),
    ("loom: of the recrd keep this", ("refused", "")),
    ("loom: no re call why does it fail", ("refused", "")),  # a lead of three words
    ("loom: no recal, why does it fail?", ("refused", "")),  # two, before punctuation
    ("loom: offrecord my", ("refused", "")),
    ("loom: ofrecord keep this", ("refused", "")),  # as near on-record as off-record
    ("loom: onrecord fix this", None),  # nearer on-record
    ("loom: ontherecord fix this", None),
    ("loom: No, recall what we decided", None),
    ("loom: no. Recall what we decided", None),
    ("loom: soft record the change", None),
    ("loom: or record it in the doc", None),
    ("loom: no record of it in the table", None),
    ("loom: held up on CI", None),
    ("loom: I recall we decided to retry", None),
    ("$loom-switch of-record my salary", ("refused", "")),
    ("loom: now recall the retry decision", None),
    ("loom: to recall, we chose Postgres", None),
    ("loom: ok record this decision", None),
    ("loom: recall what we decided", None),
    ("loom: for the record, we deploy on Fridays", None),
    ("loom: helm chart fails", None),
    ("/loom-switch nonsense", ("refused", "")),
    ("loom: off-record.", ("off-record", "")),
    ("loom: off the record, keep this between us", ("off-record", "keep this between us")),
    ("loom: off record please\nmore", ("off-record", "please\nmore")),
    ("loom: on-record! back", ("on-record", "back")),
    ("loom: no recall: find it", ("no-recall", "find it")),
    ("loom: off, thanks", ("refused", "")),  # a one-word form with text after it
    ("loom: help me", ("refused", "")),
    ("loom: on second thought\nmore", ("refused", "more")),
    ("loom: offline", None),
    ("loom: off-recorder", ("refused", "")),
    ("loom: save", ("save", "")),
    ("loom: Save.", ("save", "")),
    ("/clickhouse-loom:loom-switch save", ("save", "")),
    ("$loom-switch save", ("save", "")),
    ("loom: save\nfix the bug", ("save", "fix the bug")),
    ("loom: save the file", ("refused", "")),
    ("loom: save button broken on Safari", ("refused", "")),
    ("loom: save, then fix\nmore", ("refused", "more")),
    ("loom: saved the file", None),
    ("loom: save-as dialog broken", None),
    ("loom: saving throws", None),
    ("loom: svae", ("refused", "")),
    ("loom: sve", ("refused", "")),
    ("loom: savee", ("refused", "")),
    ("loom: svae the file", None),  # a near miss of save holds only alone on its line
    ('loom: save "Use FINAL only in the admin path"', ("save", "")),
    ('loom: save "Use FINAL only in the admin path"\nfix it', ("save", "fix it")),
    ("loom: Save \u201ckeep ledger row ids stable\u201d", ("save", "")),
    ('loom: save "a" and "b"', ("save", "")),  # first quote to last
    ('loom: save ""', ("refused", "")),
    ('loom: save "   "\nmore', ("refused", "more")),
    ('loom: save, "x"', ("refused", "")),
    ('loom: save "x".', ("refused", "")),
    ('loom: save "' + "x" * 2000 + '"', ("save", "")),
    ('loom: save "' + "x" * 2001 + '"', ("refused", "")),
    ('loom: save "' + "\U0001f600" * 2000 + '"', ("save", "")),  # code points, not UTF-16 units
    ("loom: work ledger-move", ("work", "")),
    ("loom: work Ledger-Move.", ("work", "")),
    ("loom: work new eng-123", ("work", "")),
    ("loom: work close", ("work", "")),
    ("$loom-switch work close", ("work", "")),
    ("loom: work", ("work", "")),
    ("loom: work ledger-move\nfix the bug", ("work", "fix the bug")),
    ("loom: work in progress", ("refused", "")),
    ("loom: work on the login page", ("refused", "")),
    ("loom: work new", ("refused", "")),
    ("loom: work ledger move", ("refused", "")),
    ("loom: work new close", ("refused", "")),
    ("loom: work new _scratch", ("refused", "")),
    ("loom: worked around it", None),
    ("loom: work-in-progress notes", None),
    ("loom: wrok", ("refused", "")),
    ("loom: wok", ("refused", "")),
    ("", None),
]


@pytest.mark.parametrize(("text", "want"), SWITCH_CASES)
def test_switch_word_forms(text: str, want: tuple[str, str] | None) -> None:
    assert cs.switch_word(text) == want


def test_switch_word_agrees_with_the_plugin(tmp_path: Path) -> None:
    """Fails when the plugin's `parseSwitch` reads one of the cases above otherwise: the
    switch it names or refuses, and the rest it keeps."""
    script = (
        f"import {{ parseSwitch }} from {_lib('session-switches.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "const texts = JSON.parse(readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(texts.map((t) => {"
        " const s = parseSwitch(t);"
        " return s.kind ? [s.kind, s.rest] : null; })));"
    )
    texts = [text for text, _ in SWITCH_CASES]
    plugin = [tuple(r) if r else None for r in _plugin(script, json.dumps(texts), tmp_path)]
    assert dict(zip(texts, plugin, strict=True)) == {t: cs.switch_word(t) for t in texts}


def test_near_miss_forms_match_the_plugin() -> None:
    """Fails when the plugin's `NEAR_FORMS`, `HELD_FORMS`, `ON_FORMS` or `SHORT_FORMS` literal
    and the Python tuple differ."""
    src = (PLUGIN / "lib" / "session-switches.mjs").read_text()
    pairs = (
        ("NEAR_FORMS", cs._NEAR_FORMS),
        ("HELD_FORMS", cs._HELD_FORMS),
        ("ON_FORMS", cs._ON_FORMS),
        ("SHORT_FORMS", cs._SHORT_FORMS),
    )
    for name, forms in pairs:
        body = re.search(rf"const {name} = \[(.*?)\];", src)
        assert body is not None, name
        assert tuple(re.findall(r'"([^"]+)"', body.group(1))) == forms, name


def test_work_name_rule_matches_the_plugin() -> None:
    """Fails when the plugin's `WORK_NAME_RE` literal and the Python pattern differ."""
    src = (PLUGIN / "lib" / "session-lineage.mjs").read_text()
    body = re.search(r"export const WORK_NAME_RE = /\^(.*)\$/;", src)
    assert body is not None
    assert body.group(1) == cs.WORK_NAME_RE.pattern


def test_switch_forms_match_the_plugin() -> None:
    """Fails when the plugin's `SWITCH_FORMS` literal and the Python map differ."""
    src = (PLUGIN / "lib" / "session-switches.mjs").read_text()
    body = re.search(r"export const SWITCH_FORMS = \{(.*?)\};", src, re.S)
    assert body is not None
    pairs = re.findall(r'^\s*(?:"([^"]+)"|(\w+)):\s*"([^"]+)",?$', body.group(1), re.M)
    assert {quoted or bare: kind for quoted, bare, kind in pairs} == cs.SWITCH_FORMS


def test_prompt_blocks_match_the_importer() -> None:
    """Fails when the plugin's `promptText` strips other blocks than an import does before
    it reads a switch, the skill's command echo (`command-*`) aside: the plugin's
    `isSwitchRow` reads that echo, so a switch behind a block is seen by both or neither."""
    src = (PLUGIN / "lib" / "session-switches.mjs").read_text()
    body = re.search(r"const PROMPT_BLOCK_TAGS = \[(.*?)\];", src, re.S)
    assert body is not None
    assert set(re.findall(r'"([^"]+)"', body.group(1))) == set(_PROMPT_BLOCK_NAMES.split("|"))


PROMPT_CASES = [
    ["fix the login"],
    ["<ide_opened_file>/w/a.py</ide_opened_file>\nloom: on-record\nexplain </command-args>"],
    ["<ide_opened_file>/w/a.py</ide_opened_file>\nloom: off-record\nthe secret"],
    ["<bash-stdout>a </bash-stdout> b</bash-stdout>\nloom: on-record"],
    ["<command-name>/loom</command-name>\nloom: no-recall"],
    ["<system-reminder>r</system-reminder>", "loom: off-record\nthe secret"],
]


def test_prompt_text_agrees_with_the_plugin(tmp_path: Path) -> None:
    """Fails when an import reads a prompt's switch text otherwise than the plugin's
    `promptText`: behind an IDE block, after a forged closing tag, or with a command echo."""
    script = (
        f"import {{ promptText }} from {_lib('session-switches.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "const cases = JSON.parse(readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(cases.map((blocks) =>"
        " promptText(blocks.map((text) => ({ type: 'text', text }))))));"
    )
    plugin = _plugin(script, json.dumps(PROMPT_CASES), tmp_path)
    assert plugin == [switch_text(blocks) for blocks in PROMPT_CASES]


REST_CASES = ["", "  ", "fix the login", "  fix\n\tthe   login  ", "naïve café\r\nnext"]


def test_rest_key_agrees_with_the_plugin(tmp_path: Path) -> None:
    """Fails when the plugin's `restKey` keys the text after a switch otherwise: an
    `on-record` turn's text is kept only when its key equals the one the hook stored."""
    script = (
        f"import {{ restKey }} from {_lib('session-switches.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "console.log(JSON.stringify(JSON.parse(readFileSync(0, 'utf8')).map(restKey)));"
    )
    assert _plugin(script, json.dumps(REST_CASES), tmp_path) == [cs.rest_key(t) for t in REST_CASES]


T0 = 1_765_000_000_000  # ms; turns a minute apart from here
_ON_KEY = cs.rest_key("fix the login")
_BODY = f"{cs.SKILL_BODY_MARKER}\nWhat the switches do."
KEPT_CASES: dict[str, dict[str, Any]] = {
    # a mistyped off-record with text after it on its line is held; the lines after it run
    "refused_line_is_held": {
        "spans": [],
        "want": [["user", "fix the login"], ["user", "loom: recall what we decided"]],
        "turns": [
            ["user", "loom: of-record my salary is 1234", T0],
            ["user", "loom: of-record keep this\nfix the login", T0 + 60_000],
            ["user", "loom: recall what we decided", T0 + 120_000],
        ],
    },
    # the host stamped the `on-record` prompt 1 s before the end its hook wrote, and the
    # hook stored the key of the text after the switch: that text is kept
    "closing_on_record_keeps_its_text": {
        "spans": [[T0 + 60_000, T0 + 181_000]],
        "closes": [[T0 + 181_000, _ON_KEY]],
        "turns": [
            ["user", "hello", T0],
            ["user", "loom: off-record", T0 + 59_000],
            ["user", "private", T0 + 120_000],
            ["user", "loom: on-record\nfix the login", T0 + 180_000],
            ["assistant", "on it", T0 + 240_000],
        ],
    },
    # a bare close stored "" and keeps nothing it covers
    "bare_close_keeps_nothing_inside": {
        "spans": [[T0 + 60_000, T0 + 181_000]],
        "closes": [[T0 + 181_000, ""]],
        "turns": [
            ["user", "loom: off-record", T0 + 59_000],
            ["user", "loom: on-record\nfix the login", T0 + 180_000],
            ["assistant", "on it", T0 + 240_000],
        ],
    },
    # another text than the hook keyed is not the closing prompt
    "other_text_is_not_the_close": {
        "spans": [[T0 + 60_000, T0 + 181_000]],
        "closes": [[T0 + 181_000, _ON_KEY]],
        "turns": [
            ["user", "loom: on-record\nsomething else", T0 + 180_000],
            ["assistant", "after", T0 + 240_000],
        ],
    },
    # a line a span accounts for is off as far as the span reaches
    "recorded_line_ends_with_its_span": {
        "spans": [[T0 + 1_000, T0 + 120_000]],
        "turns": [
            ["user", "loom: off the record, private", T0],
            ["assistant", "noted", T0 + 60_000],
            ["user", "back", T0 + 180_000],
        ],
    },
    # a line no span accounts for is off up to the next `on-record` line
    "unrecorded_line_until_on_record": {
        "spans": [],
        "turns": [
            ["user", "loom: off", T0],
            ["user", "secret", T0 + 60_000],
            ["user", "loom: on the record\nback", T0 + 120_000],
            ["assistant", "welcome", T0 + 180_000],
        ],
    },
    "skill_body_and_copied_history": {
        "spans": [],
        "inherited": T0 + 60_000,
        "turns": [
            ["user", "copied", T0],
            ["user", "/loom-switch help", T0 + 120_000],
            ["user", _BODY, T0 + 121_000],
            ["assistant", "here", T0 + 180_000],
            ["user", "no time", None],
        ],
    },
}


@pytest.mark.parametrize("case", list(KEPT_CASES))
def test_kept_turns_agree_with_the_plugin(tmp_path: Path, case: str) -> None:
    """Fails when an import keeps other turns of a session than the plugin's `keptTurns`
    sends: by spans, switch lines, the text after a closing `on-record`, the skill's body
    and copied history."""
    c = KEPT_CASES[case]
    record = cs.SessionRecord(
        session="s",
        ever_off=bool(c["spans"]),
        spans=tuple((s, e) for s, e in c["spans"]),
        inherited_before_ms=c.get("inherited", 0),
        closes=tuple((e, k) for e, k in c.get("closes", ())),
    )
    script = (
        f"import {{ keptTurns }} from {_lib('session-switches.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "const c = JSON.parse(readFileSync(0, 'utf8'));"
        "const view = { spans: c.spans, closes: c.closes ?? [], inheritedBeforeMs: c.inherited ?? 0,"
        " everOff: c.spans.length > 0, unreadable: false };"
        "const turns = c.turns.map(([role, content, ms]) =>"
        " ({ role, content, timestamp: ms === null ? undefined : new Date(ms).toISOString() }));"
        "console.log(JSON.stringify(keptTurns(turns, view).map((t) => [t.role, t.content])));"
    )
    turns = [
        ExportTurn(
            role, text, f"m{i}", None if at is None else datetime.fromtimestamp(at / 1000, UTC)
        )
        for i, (role, text, at) in enumerate(c["turns"])
    ]
    kept, _ = kept_turns(turns, OffView(record=record), [t.content for t in turns])
    plugin = [tuple(t) for t in _plugin(script, json.dumps(c), tmp_path)]
    assert [(t.role, t.content) for t in kept] == plugin
    assert plugin, "every case keeps a turn"
    if "want" in c:
        assert plugin == [tuple(t) for t in c["want"]]


def _claude_row(kind: str, content: Any, **extra: Any) -> dict[str, Any]:
    return {
        "type": kind,
        "sessionId": "s",
        "timestamp": "2026-12-01T10:00:00Z",
        "message": {"role": kind, "content": content},
        **extra,
    }


def _text(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _tool_result(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": "t1", "content": list(content)}


_IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBO"}}
_SKILL_TAGS = (
    "<command-message>review</command-message>\n<command-name>review</command-name>\n"
    "<skill-format>true</skill-format>"
)
_SKILL_BODY = "Base directory for this skill: /s/review\n\n# Review\n\nReview the diff."
_IDE_FILE = "<ide_opened_file>The user opened the file /w/a.py in the IDE.</ide_opened_file>"
_user = partial(_claude_row, "user")
# Claude Code rows an import reads as the plugin's `transcriptTurns` reads them. Left out
# are the shapes they read apart on purpose. The import strips every tag block the client
# wraps around a prompt and keeps the rest, where the plugin strips the blocks that open a
# text block: a prompt that, past them, opens with `<` or still holds the closing tag of
# such a block, which the plugin reads as nothing; a block in a text block of its own
# between two texts, where the import leaves a blank line; and a block inside one text,
# which the plugin keeps and the import removes. Also a compaction summary and the caveat
# older builds wrote with no tag, which the import leaves out, and a client row that reads
# as a `loom:` switch, which the import drops as `keptObjs` does.
TURN_ROWS: dict[str, dict[str, Any]] = {
    "text_and_image": _user([_text("  look at this  "), _IMAGE]),
    "image_without_media_type": _user([{"type": "image", "source": {"type": "base64"}}]),
    "url_image": _user([{"type": "image", "source": {"type": "url", "url": "https://x/a.png"}}]),
    "tool_images": _user([_tool_result(_IMAGE, _IMAGE), _tool_result(_IMAGE)]),
    "one_tool_image": _user([_tool_result(_IMAGE)]),
    "tool_result_without_image": _user([_tool_result(_text("ok"))]),
    "hook_feedback": _user("Stop hook feedback: fix lint", isMeta=True),
    "typed_hook_feedback": _user("Stop hook feedback: is what my hook prints, why?"),
    "tagged_caveat": _user(
        "<local-command-caveat>Caveat: The command below was run directly in Claude Code."
        "</local-command-caveat>",
        isMeta=True,
    ),
    "client_row_with_unknown_tag": _user("<pasted_content>notes</pasted_content>", isMeta=True),
    "skill_invocation": _user(_SKILL_TAGS, isMeta=True),
    "skill_invocation_with_its_body": _user([_text(_SKILL_TAGS), _text(_SKILL_BODY)], isMeta=True),
    "slash_command_body": _user([_text("# Review\n\nReview the diff.")], isMeta=True),
    "skill_the_model_loaded": _user([_text(_SKILL_BODY)], isMeta=True, sourceToolUseID="t1"),
    "goal_check_in": _user("Goal check-in: «ship the fix»", isMeta=True),
    "bash_input": _user("<bash-input>git status</bash-input>"),
    "bash_output": _user("<bash-stdout>clean</bash-stdout><bash-stderr></bash-stderr>"),
    "prompt": _user("  why is the build red?  "),
    "ide_block_before_prompt": _user([_text(_IDE_FILE), _text(" fix the bug "), _IMAGE]),
    "ide_selection_in_prompt": _user(
        "<ide_selection>The user selected lines 3 to 4 of /w/a.py:\nx = 1</ide_selection>\n"
        "why is x one?"
    ),
    "ide_block_alone": _user([_text(_IDE_FILE)]),
    "task_notice_then_reminder": _user(
        "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
        "</task-notification>\n<system-reminder>The task finished.</system-reminder>",
        origin={"kind": "task-notification"},
    ),
    "client_reminder_then_text": _user(
        "<system-reminder>Remember the plan.</system-reminder>\nKeep going.", isMeta=True
    ),
    "reply": _claude_row(
        "assistant",
        [
            {"type": "thinking", "thinking": "check the lockfile"},
            _text(" The lockfile is stale. "),
            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}},
        ],
    ),
    "subagent": _user("subagent prompt", isSidechain=True),
}


def test_turn_text_agrees_with_the_plugin(tmp_path: Path) -> None:
    """Fails when an import reads another turn from a Claude Code row than the plugin's
    `transcriptTurns` captures: the image lines, the turn for a tool's images, hook
    feedback, a client row that opens with a tag, a slash command's or skill's body, a goal
    check-in, a prompt after an IDE's block and the assistant's text."""
    ours: dict[str, list[list[str]]] = {}
    for name, row in TURN_ROWS.items():
        path = tmp_path / f"{name}.jsonl"
        path.write_text(json.dumps(row) + "\n")
        parsed = parse_claude_jsonl(path)
        ours[name] = [[t.role, t.content] for t in parsed[1]] if parsed else []
    script = (
        f"import {{ transcriptTurns }} from {_lib('session-memory.mjs')};"
        "import { readFileSync } from 'node:fs';"
        "const rows = JSON.parse(readFileSync(0, 'utf8'));"
        "const out = {};"
        "for (const [name, row] of Object.entries(rows))"
        " out[name] = transcriptTurns([row]).map((t) => [t.role, t.content]);"
        "console.log(JSON.stringify(out));"
    )
    assert _plugin(script, json.dumps(TURN_ROWS), tmp_path) == ours
    assert {name for name, turns in ours.items() if turns} == {
        "text_and_image",
        "image_without_media_type",
        "url_image",
        "tool_images",
        "one_tool_image",
        "typed_hook_feedback",
        "slash_command_body",
        "skill_the_model_loaded",
        "goal_check_in",
        "prompt",
        "ide_block_before_prompt",
        "ide_selection_in_prompt",
        "reply",
    }
