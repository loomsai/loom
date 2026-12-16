"""Each coding tool's session store, read as the tool writes it: where it lives (and the
variable that moves it), how its log is replayed, which project a session belongs to,
what is left out, and that a store in a format nobody knows is skipped by name."""

from __future__ import annotations

import json
import nturl2path
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.cli._transcripts import (
    CLIENT_IDS,
    checkout_root,
    claude_code,
    client,
    codex,
    copilot_cli,
    cursor,
    gemini,
    opencode,
    scan_sessions,
    select_sessions,
    vscode_copilot,
    vscode_layout,
)
from server.cli._transcripts.model import ScanContext, SessionInfo, Skipped
from server.cli._transcripts.vscode_layout import path_of, uri_path, user_dir
from server.identity.app.token_clients import CONFIG_PATHS
from tests.unit.transcript_source_fixtures import (
    clean_client_env,
    copilot_events,
    cursor_agent_messages,
    cursor_composer,
    gemini_messages,
    iso,
    ms,
    oc_session,
    project_hash,
    protobuf_children,
    times,
    vscode_requests,
    vscode_state,
    vscode_user,
    write_claude_session,
    write_codex_session,
    write_copilot_cli_events,
    write_cursor_agent_store,
    write_cursor_state_db,
    write_cursor_workspace_db,
    write_gemini_json,
    write_gemini_jsonl,
    write_gemini_registry,
    write_opencode_db,
    write_opencode_tree,
    write_vscode_json,
    write_vscode_jsonl,
    write_vscode_workspace,
)


def _ctx(home: Path, **env: str) -> ScanContext:
    # This OS: VS Code and Cursor keep their user folder where the OS says.
    return ScanContext(home, env, sys.platform, [], say=lambda _t: None)


def _texts(info: SessionInfo, ctx: ScanContext) -> list[tuple[str, str]]:
    return [(t.role, t.content) for t in client(info.client).turns(info, ctx)]


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    return clean_client_env(monkeypatch, tmp_path)


TURNS = [("user", "hello"), ("assistant", "hi there")]


def test_claude_code_honours_claude_config_dir(home: Path, tmp_path: Path) -> None:
    write_claude_session(home, "in-home", TURNS)
    moved = tmp_path / "claude-config"
    write_claude_session(home, "moved", TURNS, config_dir=moved, cwd="/work/moved")
    [info] = claude_code.scan(_ctx(home, CLAUDE_CONFIG_DIR=str(moved)))
    assert (info.client, info.session_id, info.project) == ("claude-code", "moved", "/work/moved")
    assert [i.session_id for i in claude_code.scan(_ctx(home))] == ["in-home"]


def test_codex_honours_codex_home(home: Path, tmp_path: Path) -> None:
    write_codex_session(home, "in-home", TURNS)
    moved = tmp_path / "codex-home"
    write_codex_session(home, "moved", TURNS, codex_home=moved, cwd="/work/moved")
    [info] = codex.scan(_ctx(home, CODEX_HOME=str(moved)))
    assert (info.client, info.session_id, info.project) == ("codex", "moved", "/work/moved")
    assert [i.session_id for i in codex.scan(_ctx(home))] == ["in-home"]


def _msg(mid: str, kind: str, content: Any, at: str) -> dict[str, Any]:
    return {"id": mid, "type": kind, "content": content, "timestamp": at}


def test_gemini_jsonl_applies_rewind_patch_and_upsert(home: Path) -> None:
    at = [iso(t) for t in times(9)]
    root = home / ".gemini"
    write_gemini_jsonl(
        root,
        "app",
        "g1",
        [
            _msg("m0", "user", "first", at[0]),
            _msg("m1", "gemini", "draft", at[1]),
            _msg("m1", "gemini", "final answer", at[1]),  # upsert by id
            _msg("m2", "user", "second", at[2]),
            _msg("m3", "gemini", "reply to second", at[3]),
            {"$rewindTo": "m2"},  # drops m2 and everything after it
            _msg("m4", "user", "third", at[4]),
            {"$patch": {"id": "m4", "content": "third, edited"}},
            _msg("m5", "gemini", "removed", at[5]),
            _msg("m6", "gemini", "kept", at[6]),
            {"$patch": {"removeIds": ["m5"]}},
            _msg("m7", "user", "moved last", at[7]),
            {"$patch": {"orderIds": ["m0", "m1", "m4", "m6", "m7"]}},
            {"$set": {"summary": "a chat"}},
        ],
    )
    ctx = _ctx(home)
    [info] = gemini.scan(ctx)
    turns = gemini.turns(info, ctx)
    assert [(t.role, t.content) for t in turns] == [
        ("user", "first"),
        ("assistant", "final answer"),
        ("user", "third, edited"),
        ("assistant", "kept"),
        ("user", "moved last"),
    ]
    assert [t.timestamp for t in turns] == [at[0], at[1], at[4], at[6], at[7]]
    assert [t.native_id for t in turns] == ["m0", "m1", "m4", "m6", "m7"]
    assert (info.first_ts, info.last_ts) == (at[0], at[7])
    assert ctx.skipped == []


def test_gemini_legacy_json_and_jsonl_copy_dedupe_by_session(home: Path) -> None:
    root = home / ".gemini"
    at = times(3)
    write_gemini_json(root, "app", "g1", gemini_messages(TURNS, start=at[0]))
    longer = gemini_messages([*TURNS, ("user", "and then")], start=at[0])
    jsonl = write_gemini_jsonl(root, "app", "g1", longer)
    ctx = _ctx(home)
    assert len(list(gemini.scan(ctx))) == 2  # the store holds both copies
    [info] = scan_sessions(ctx, ["gemini"])
    assert info.path == jsonl and info.session_id == "g1"
    assert _texts(info, ctx)[-1] == ("user", "and then")


def test_gemini_project_from_project_root_registry_or_hash(home: Path) -> None:
    root = home / ".gemini"
    write_gemini_registry(root, "a", "/work/a")
    write_gemini_registry(root, "b", "/work/b", project_root_file=False)
    for folder in "abc":
        write_gemini_json(
            root, folder, f"g-{folder}", gemini_messages(TURNS), project=f"/work/{folder}"
        )
    found = {i.session_id: i for i in scan_sessions(_ctx(home), ["gemini"])}
    assert {sid: i.project for sid, i in found.items()} == {
        "g-a": "/work/a",
        "g-b": "/work/b",
        "g-c": "",  # known only by its hash
    }
    assert found["g-c"].project_hash == project_hash("/work/c")
    sessions = list(found.values())
    assert [i.session_id for i in select_sessions(sessions, under=Path("/work/c"))] == ["g-c"]
    assert [i.session_id for i in select_sessions(sessions, projects=["/work/c"])] == ["g-c"]
    assert select_sessions(sessions, under=Path("/work/c/sub")) == []  # the exact root only
    assert [i.session_id for i in select_sessions(sessions, under=Path("/work/a"))] == ["g-a"]


def test_gemini_skips_subagent_and_ignored_user_lines(home: Path) -> None:
    root = home / ".gemini"
    at = [iso(t) for t in times(8)]
    write_gemini_json(root, "app", "sub", gemini_messages(TURNS), kind="subagent")
    messages = [
        _msg("m0", "user", "/memory show", at[0]),
        _msg("m1", "user", "?", at[1]),
        _msg("m2", "user", "<session_context>cwd</session_context>", at[2]),
        {**_msg("m3", "user", "expanded @file text", at[3]), "displayContent": "read @file"},
        _msg("m4", "info", "Loaded 3 tools", at[4]),
        _msg(
            "m5", "gemini", [{"text": "thinking", "thought": True}, {"text": "the answer"}], at[5]
        ),
        _msg("m6", "error", "quota", at[6]),
        _msg("m7", "gemini", "", at[7]),
    ]
    write_gemini_json(root, "app", "main", messages)
    ctx = _ctx(home)
    [info] = gemini.scan(ctx)
    assert info.session_id == "main" and ctx.skipped == []
    assert _texts(info, ctx) == [("user", "read @file"), ("assistant", "the answer")]


def _oc(home: Path, **env: str) -> tuple[ScanContext, dict[str, SessionInfo]]:
    ctx = _ctx(home, **env)
    return ctx, {i.session_id: i for i in scan_sessions(ctx, ["opencode"])}


def _oc_dir(home: Path) -> Path:
    return home / ".local" / "share" / "opencode"


def test_opencode_v2_parts_and_inline_content(home: Path) -> None:
    turns = [("user", "plan it"), ("assistant", "step one\n\nstep two"), ("user", "go")]
    parts = oc_session("parts", turns)
    write_opencode_db(_oc_dir(home) / "opencode.db", v2=[parts])
    write_opencode_db(
        _oc_dir(home) / "opencode-inline.db",
        v2=[oc_session("inline", turns, directory="/work/other")],
        parts=False,
    )
    ctx, found = _oc(home)
    assert set(found) == {"parts", "inline"}
    for info in found.values():
        got = opencode.turns(info, ctx)
        assert [(t.role, t.content) for t in got] == turns
        assert [t.native_id for t in got] == [f"{info.session_id}-m{i}" for i in range(3)]
    assert found["inline"].project == "/work/other"
    got = opencode.turns(found["parts"], ctx)
    assert [t.timestamp for t in got] == [iso(m.at) for m in parts.messages]
    assert ctx.skipped == []


def test_opencode_prefers_v2_then_v1_then_json_tree(home: Path) -> None:
    data = _oc_dir(home)
    one = [("user", "q")]
    write_opencode_db(
        data / "opencode.db",
        v2=[oc_session("a", [("user", "from v2")])],
        v1=[oc_session("a", [("user", "from v1")]), oc_session("b", [("user", "b from v1")])],
    )
    write_opencode_tree(
        data,
        [
            oc_session("a", [("user", "from tree")]),
            oc_session("b", [("user", "b from tree")]),
            oc_session("c", [("user", "c from tree"), *one]),
        ],
    )
    ctx, found = _oc(home)
    assert {sid: _texts(i, ctx)[0][1] for sid, i in found.items()} == {
        "a": "from v2",
        "b": "b from v1",
        "c": "c from tree",
    }
    assert found["c"].path.suffix == ".json"
    assert ctx.skipped == []


def test_opencode_reads_v2_beside_1x_tables_in_an_unknown_format(home: Path) -> None:
    """Fails when 1.x tables the reader does not know hide the 2.x sessions of the same
    store: those are read, and the store is named for its 1.x sessions."""
    db = write_opencode_db(
        _oc_dir(home) / "opencode.db",
        v2=[oc_session("a", TURNS)],
        v1=[oc_session("b", [("user", "b from v1")])],
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("ALTER TABLE part RENAME COLUMN session_id TO sid")
    ctx, found = _oc(home)
    assert set(found) == {"a"} and _texts(found["a"], ctx) == TURNS
    assert [(s.path, s.reason) for s in ctx.skipped] == [
        (db, "opencode 1.x tables in an unknown format")
    ]


def test_opencode_skips_child_sessions_and_incomplete_assistant(home: Path) -> None:
    data = _oc_dir(home)
    v2 = oc_session("v2", [("user", "ask"), ("assistant", "done"), ("assistant", "writing")])
    v2.messages[2].completed = False
    v1 = oc_session("v1", [("user", "ask"), ("assistant", "short"), ("assistant", "answer")])
    v1.messages[1].summary = True
    write_opencode_db(data / "opencode.db", v2=[v2, oc_session("child-2", TURNS, parent="v2")])
    write_opencode_db(data / "opencode-old.db", v1=[v1, oc_session("child-1", TURNS, parent="v1")])
    write_opencode_tree(data, [oc_session("child-t", TURNS, parent="v1")])
    ctx, found = _oc(home)
    assert set(found) == {"v2", "v1"}
    assert _texts(found["v2"], ctx) == [("user", "ask"), ("assistant", "done")]
    assert _texts(found["v1"], ctx) == [("user", "ask"), ("assistant", "answer")]


def test_opencode_store_that_must_be_copied_is_copied_once_per_run(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every opencode session lives in one store: the scan and each session's turns read
    the one copy of a store that cannot be read in place, and the run deletes it."""
    db = write_opencode_db(
        _oc_dir(home) / "opencode.db",
        v2=[oc_session("a", TURNS), oc_session("b", TURNS, directory="/work/b")],
    )
    (db.parent / "opencode.db-journal").write_bytes(b"")  # a journal left by a crash
    copied: list[str] = []
    real = shutil.copyfile

    def copyfile(src: Path, dst: Path) -> Path:
        out = real(src, dst)
        copied.append(Path(src).name)
        return out

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    said: list[str] = []
    ctx = ScanContext(home, {}, "linux", [], say=said.append)
    try:
        found = {i.session_id: i for i in scan_sessions(ctx, ["opencode"])}
        assert {sid: _texts(info, ctx) for sid, info in found.items()} == {"a": TURNS, "b": TURNS}
    finally:
        ctx.copies.close()
    assert copied == ["opencode.db", "opencode.db-journal"]
    assert len(said) == 1 and said[0].startswith(f"copying {db} (")
    assert list((tmp_path / "tmp").iterdir()) == []


def test_opencode_db_path_honours_opencode_db_and_xdg(home: Path, tmp_path: Path) -> None:
    write_opencode_db(_oc_dir(home) / "opencode.db", v2=[oc_session("default", TURNS)])
    write_opencode_db(_oc_dir(home) / "named.db", v2=[oc_session("relative", TURNS)])
    absolute = write_opencode_db(tmp_path / "x" / "abs.db", v2=[oc_session("absolute", TURNS)])
    xdg = tmp_path / "xdg"
    write_opencode_db(xdg / "opencode" / "opencode-dev.db", v2=[oc_session("xdg", TURNS)])
    assert set(_oc(home)[1]) == {"default"}
    assert set(_oc(home, OPENCODE_DB="named.db")[1]) == {"relative"}
    assert set(_oc(home, OPENCODE_DB=str(absolute))[1]) == {"absolute"}
    assert set(_oc(home, XDG_DATA_HOME=str(xdg))[1]) == {"xdg"}
    assert set(_oc(home, OPENCODE_DB="missing.db")[1]) == set()


# ---- GitHub Copilot in VS Code ----------------------------------------------------------


def _vscode(home: Path, **env: str) -> tuple[ScanContext, dict[str, SessionInfo]]:
    ctx = _ctx(home, **env)
    return ctx, {i.session_id: i for i in scan_sessions(ctx, ["vscode"])}


def test_vscode_json_v3_skips_hidden_requests(home: Path) -> None:
    at = times(8)
    requests = [
        {
            "requestId": "r0",
            "timestamp": ms(at[0]),
            "message": {"text": "explain the cache", "parts": []},
            "response": [
                {"kind": "thinking", "value": "hmm"},
                {"value": "It keeps "},
                {"kind": "inlineReference", "inlineReference": {"path": "/x"}},
                {"kind": "markdownContent", "content": {"value": "hot keys."}},
            ],
            "responseTimestamp": ms(at[1]),
            "modelState": {"value": 1, "completedAt": ms(at[1])},
        },
        {"requestId": "r1", "timestamp": ms(at[2]), "message": "hidden", "isHidden": True},
        {
            "requestId": "r2",
            "timestamp": ms(at[3]),
            "message": "dropped",
            "response": [{"value": "x"}],
            "shouldBeRemovedOnSend": {"requestId": "r2"},
        },
        {
            "requestId": "r3",
            "timestamp": ms(at[4]),
            "message": "a string message",  # versions before the parts
            "response": "a bare string answer",
            "modelState": {"value": 1, "completedAt": ms(at[5])},
        },
        {
            "requestId": "r4",
            "timestamp": ms(at[6]),
            "message": {"text": "still answering?"},
            "response": [{"value": "half an ans"}],
            "modelState": {"value": 0},
        },
    ]
    write_vscode_json(vscode_user(home), "ws1", "v1", requests)
    ctx, found = _vscode(home)
    turns = vscode_copilot.turns(found["v1"], ctx)
    assert [(t.role, t.content) for t in turns] == [
        ("user", "explain the cache"),
        ("assistant", "It keeps hot keys."),
        ("user", "a string message"),
        ("assistant", "a bare string answer"),
        ("user", "still answering?"),
    ]
    assert [t.timestamp for t in turns] == [iso(at[i]) for i in (0, 1, 4, 5, 6)]
    assert [t.native_id for t in turns] == ["r0", "r0", "r3", "r3", "r4"]
    assert (found["v1"].first_ts, found["v1"].last_ts) == (iso(at[0]), iso(at[6]))
    assert ctx.skipped == []


def test_vscode_jsonl_mutation_log_replay(home: Path) -> None:
    user = vscode_user(home)
    first, second, third = vscode_requests(
        [("user", "one"), ("assistant", "1"), ("user", "two"), ("assistant", "2"), ("user", "3")]
    )
    answer = [{"value": "the second answer"}]
    write_vscode_jsonl(
        user,
        "ws1",
        "log",
        [
            {"kind": 0, "v": vscode_state("log", [first])},
            {"kind": 2, "k": ["requests"], "v": [{**second, "response": [], "modelState": {}}]},
            {"kind": 1, "k": ["requests", 1, "response"], "v": answer},
            {"kind": 1, "k": ["requests", 1, "modelState"], "v": second["modelState"]},
            {"kind": 1, "k": ["customTitle"], "v": "a title"},
            {"kind": 3, "k": ["customTitle"]},
        ],
    )
    # A push with `i` cuts the array first: the second request is replaced.
    write_vscode_jsonl(
        user,
        "ws1",
        "cut",
        [
            {"kind": 0, "v": vscode_state("cut", [first, second])},
            {"kind": 2, "k": ["requests"], "v": [third], "i": 1},
        ],
    )
    bad = write_vscode_jsonl(
        user,
        "ws1",
        "bad",
        [
            {"kind": 0, "v": vscode_state("bad", [first])},
            {"kind": 1, "k": ["requests", 5, "response"], "v": answer},  # no request 5
        ],
    )
    ctx, found = _vscode(home)
    assert set(found) == {"log", "cut"}
    assert _texts(found["log"], ctx) == [
        ("user", "one"),
        ("assistant", "1"),
        ("user", "two"),
        ("assistant", "the second answer"),
    ]
    assert _texts(found["cut"], ctx) == [("user", "one"), ("assistant", "1"), ("user", "3")]
    assert ctx.skipped == [Skipped(bad, vscode_copilot.UNKNOWN)]


def test_vscode_workspace_copies_dedupe(home: Path) -> None:
    user = vscode_user(home)
    at = times(4)
    short = vscode_requests(TURNS, start=at[0])
    longer = vscode_requests([*TURNS, ("user", "and then")], start=at[0])
    write_vscode_json(user, "old-ws", "s1", short)
    copy = write_vscode_json(user, "new-ws", "s1", longer)
    # A `.json` beside the `.jsonl` of the same session is the copy VS Code left behind.
    write_vscode_json(user, "log-ws", "s2", longer)
    log = write_vscode_jsonl(user, "log-ws", "s2", [{"kind": 0, "v": vscode_state("s2", short)}])
    ctx = _ctx(home)
    assert len(list(vscode_copilot.scan(ctx))) == 3
    found = {i.session_id: i for i in scan_sessions(ctx, ["vscode"])}
    assert (found["s1"].path, found["s2"].path) == (copy, log)
    assert _texts(found["s1"], ctx)[-1] == ("user", "and then")
    assert _texts(found["s2"], ctx) == TURNS


def test_vscode_project_from_working_directory_or_workspace_json(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = vscode_user(home)
    requests = vscode_requests(TURNS)
    write_vscode_json(user, "a", "wd", requests, workingDirectory="/work/wd")
    write_vscode_workspace(user, "b", folder="file:///work/my%20app")
    write_vscode_json(user, "b", "folder", requests)
    write_vscode_workspace(user, "c", workspace="file:///work/multi/team.code-workspace")
    write_vscode_json(user, "c", "multi", requests)
    write_vscode_workspace(user, "d", folder="vscode-remote://ssh-remote%2Bbox/srv/app")
    write_vscode_json(user, "d", "remote", requests)
    write_vscode_json(user, None, "empty", requests)
    write_vscode_json(vscode_user(home, "Code - Insiders"), "e", "insiders", requests)
    _, found = _vscode(home)
    assert {sid: i.project for sid, i in found.items()} == {
        "wd": "/work/wd",
        "folder": "/work/my app",
        "multi": "/work/multi",
        "remote": "vscode-remote://ssh-remote%2Bbox/srv/app",  # never a folder here
        "empty": "",
        "insiders": "",
    }
    # Resolved as a path, the URI would lie under the current directory's checkout.
    monkeypatch.chdir(tmp_path)
    for root in (Path("/srv/app"), checkout_root(Path.cwd())):
        assert select_sessions(list(found.values()), under=root) == []
    for named in ("app", "vscode-remote://ssh-remote%2Bbox/srv/app"):
        picked = select_sessions(list(found.values()), projects=[named])
        assert [i.session_id for i in picked] == ["remote"]
    appdata = tmp_path / "appdata"
    win = ScanContext(home, {"APPDATA": str(appdata)}, "win32", [], say=lambda _t: None)
    mac = ScanContext(home, {}, "darwin", [], say=lambda _t: None)
    xdg = ScanContext(home, {"XDG_CONFIG_HOME": str(tmp_path)}, "linux", [], say=lambda _t: None)
    linux = ScanContext(home, {}, "linux", [], say=lambda _t: None)
    assert user_dir(win, "Code") == appdata / "Code" / "User"
    assert user_dir(linux, "Code") == home / ".config" / "Code" / "User"
    assert user_dir(mac, "Cursor") == home / "Library" / "Application Support" / "Cursor" / "User"
    assert user_dir(xdg, "Code") == tmp_path / "Code" / "User"


def test_folder_uris_become_local_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = "vscode-remote://ssh-remote%2Bbox/srv/app"
    parts = {"scheme": "vscode-remote", "authority": "ssh-remote+box", "path": "/srv/app"}
    assert path_of({**parts, "fsPath": "/srv/app", "external": remote}) == remote
    assert path_of({**parts, "fsPath": "/srv/app"}) == ""
    assert path_of({"scheme": "file", "path": "/work/100%25 done"}) == "/work/100%25 done"
    # Windows: VS Code writes the drive's colon percent-encoded.
    monkeypatch.setattr(vscode_layout, "url2pathname", nturl2path.url2pathname)
    assert uri_path("file:///c%3A/Users/me/proj") == "C:\\Users\\me\\proj"
    assert path_of({"scheme": "file", "path": "/c:/Users/me/proj"}) == "C:\\Users\\me\\proj"


# ---- GitHub Copilot CLI -----------------------------------------------------------------


def _event(kind: str, eid: str, at: datetime, **data: Any) -> dict[str, Any]:
    return {"type": kind, "id": eid, "timestamp": iso(at), "parentId": None, "data": data}


def test_copilot_cli_events_apply_rewind_and_skip_subagent(home: Path) -> None:
    at = times(14)
    events = [
        *copilot_events("c1", [("user", "first"), ("assistant", "first answer")], start=at[0]),
        _event("user.message", "u2", at[3], content="rewound away"),
        _event("assistant.message", "a2", at[4], messageId="m-a2", content="gone too"),
        _event("session.snapshot_rewind", "rw1", at[5], upToEventId="u2", eventsRemoved=2),
        _event("user.message", "u3", at[6], content="second"),
        {**_event("assistant.message", "sub", at[7], content="subagent"), "agentId": "a-1"},
        {**_event("session.snapshot_rewind", "sub-rw", at[7], upToEventId="u3"), "agentId": "a-1"},
        {**_event("user.message", "cp", at[8], content="replayed"), "checkpoint": True},
        {**_event("assistant.message", "eph", at[9], content="streaming"), "ephemeral": True},
        _event("user.message", "sk", at[10], content="skill prompt", source="skill-review"),
        _event("user.message", "ag", at[11], content="agent text", agentAuthored=True),
        _event("user.message", "ap", at[11], content="continue", isAutopilotContinuation=True),
        _event("assistant.message", "a3", at[12], messageId="m-a3", content="dropped"),
        _event("session.snapshot_rewind", "rw2", at[13], upToEventId="u3", eventIds=["a3"]),
        _event("assistant.message", "a4", at[13], messageId="m-a4", content="second answer"),
    ]
    write_copilot_cli_events(home, "c1", events)
    ctx = _ctx(home)
    [info] = copilot_cli.scan(ctx)
    assert (info.client, info.session_id, info.project) == ("copilot-cli", "c1", "/work/app")
    turns = copilot_cli.turns(info, ctx)
    assert [(t.role, t.content) for t in turns] == [
        ("user", "first"),
        ("assistant", "first answer"),
        ("user", "second"),
        ("assistant", "second answer"),
    ]
    assert [t.native_id for t in turns] == ["c1-m1", "c1-m2", "u3", "m-a4"]
    assert [t.timestamp for t in turns] == [iso(at[1]), iso(at[2]), iso(at[6]), iso(at[13])]
    assert ctx.skipped == []


def test_copilot_cli_merges_assistant_chunks(home: Path, tmp_path: Path) -> None:
    at = times(5)
    moved = tmp_path / "copilot-home"
    events = [
        *copilot_events("flat", [("user", "write it")], start=at[0]),
        _event("assistant.message", "e2", at[2], messageId="m", content="world", chunkIndex=1),
        _event("assistant.message", "e3", at[3], messageId="m", content="hello ", chunkIndex=0),
        _event("user.message", "e4", at[4], content="thanks"),
        # Answers with neither a `messageId` nor an envelope `id` are joined to no other.
        {"type": "assistant.message", "timestamp": iso(at[4]), "data": {"content": "one"}},
        {"type": "assistant.message", "timestamp": iso(at[4]), "data": {"content": "two"}},
    ]
    events[0]["data"].pop("sessionId")  # the file name names the session
    write_copilot_cli_events(home, "flat", events, copilot_home=moved, flat=True)
    write_copilot_cli_events(home, "in-home", copilot_events("in-home", TURNS))
    ctx = _ctx(home, COPILOT_HOME=str(moved))
    [info] = copilot_cli.scan(ctx)
    assert info.session_id == "flat"
    turns = copilot_cli.turns(info, ctx)
    assert [(t.role, t.content) for t in turns] == [
        ("user", "write it"),
        ("assistant", "hello world"),
        ("user", "thanks"),
        ("assistant", "one"),
        ("assistant", "two"),
    ]
    assert turns[1].timestamp == iso(at[2])
    assert [t.native_id for t in turns[-2:]] == ["", ""]
    assert [i.session_id for i in copilot_cli.scan(_ctx(home))] == ["in-home"]


# ---- Cursor -----------------------------------------------------------------------------


def _cursor(home: Path) -> tuple[ScanContext, dict[str, SessionInfo]]:
    ctx = _ctx(home)
    return ctx, {i.session_id: i for i in scan_sessions(ctx, ["cursor"])}


def test_cursor_composer_headers_order_bubbles(home: Path) -> None:
    turns = [("user", "why is it slow"), ("assistant", "an N+1 query"), ("user", "fix it")]
    at = times(3)
    composer = cursor_composer("c1", turns, start=at[0])
    tool = {"bubbleId": "c1-tool", "type": 2, "text": "", "toolFormerData": {}}
    composer.bubbles.insert(2, tool)
    last = composer.bubbles[3]
    last["rawText"] = last.pop("text")
    last.pop("createdAt")
    last["timestamp"] = ms(at[2])
    write_cursor_state_db(
        vscode_user(home, "Cursor"),
        [composer],
        rows=[("bubbleId:c1:orphan", b"null"), ("composerData:broken", b"{not json")],
    )
    ctx, found = _cursor(home)
    assert set(found) == {"c1"}
    got = cursor.turns(found["c1"], ctx)
    assert [(t.role, t.content) for t in got] == turns
    assert [t.native_id for t in got] == ["c1-b3", "c1-b2", "c1-b1"]
    assert [t.timestamp for t in got] == [iso(t) for t in at]
    assert found["c1"].first_ts == iso(at[0])
    assert ctx.skipped == []


def test_cursor_legacy_inline_conversation(home: Path) -> None:
    # A value stored as TEXT: its listed size is its bytes, not its characters.
    text = json.dumps(
        {"composerId": "text", "conversation": [{"type": 1, "text": "café ✓"}]},
        ensure_ascii=False,
    )
    write_cursor_state_db(
        vscode_user(home, "Cursor"),
        [cursor_composer("old", TURNS, inline=True), cursor_composer("draft", [])],
        rows=[("composerData:text", text)],
    )
    ctx, found = _cursor(home)
    assert set(found) == {"old", "text"}
    assert _texts(found["old"], ctx) == TURNS
    assert _texts(found["text"], ctx) == [("user", "café ✓")]
    assert found["text"].size_bytes == len(text.encode()) > len(text)
    assert ctx.skipped == []


def test_cursor_project_from_composer_headers(home: Path) -> None:
    user = vscode_user(home, "Cursor")
    by_bubble = cursor_composer("by-bubble", TURNS, folder="")
    by_bubble.bubbles[0]["workspaceProjectDir"] = "/work/bubble"
    by_uri = cursor_composer("by-uri", TURNS, folder="", inline=True)
    by_uri.bubbles[0]["workspaceUris"] = ["file:///work/uri"]
    remote = cursor_composer("remote", TURNS, folder="")
    remote.uri = {
        "$mid": 1,
        "scheme": "vscode-remote",
        "authority": "ssh-remote+box",
        "path": "/srv/app",
        "fsPath": "/srv/app",
        "external": "vscode-remote://ssh-remote%2Bbox/srv/app",
    }
    composers = [
        cursor_composer("by-header", TURNS, folder="/work/header"),
        cursor_composer("by-workspace", TURNS, folder=""),
        by_bubble,
        by_uri,
        remote,
        cursor_composer("nowhere", TURNS, folder=""),
    ]
    write_cursor_state_db(user, composers)
    write_cursor_workspace_db(user, "ws1", "/work/older", ["by-workspace", "by-header"])
    _, found = _cursor(home)
    assert {sid: i.project for sid, i in found.items()} == {
        "by-header": "/work/header",
        "by-workspace": "/work/older",
        "by-bubble": "/work/bubble",
        "by-uri": "/work/uri",
        "remote": "vscode-remote://ssh-remote%2Bbox/srv/app",  # not the local /srv/app
        "nowhere": "",
    }


def test_cursor_unknown_composer_format_counted(home: Path) -> None:
    unknown = [
        (f"composerData:u{i}", json.dumps({"_v": 99, "composerId": f"u{i}", "turns": []}))
        for i in range(2)
    ]
    db = write_cursor_state_db(
        vscode_user(home, "Cursor"), [cursor_composer("fine", TURNS)], rows=unknown
    )
    ctx, found = _cursor(home)
    assert set(found) == {"fine"}
    assert ctx.skipped == [Skipped(db, "2 Cursor conversations in an unknown format")]


def test_cursor_agent_store_decodes_root_blob(home: Path, tmp_path: Path) -> None:
    turns = [("user", "add a test"), ("assistant", "added"), ("user", "add a test")]
    messages = cursor_agent_messages(turns)
    messages.insert(3, {"role": "tool", "content": [{"type": "tool-result", "result": "ok"}]})
    [start] = times(1)
    moved = tmp_path / "cursor-config"
    write_cursor_agent_store(
        home, "agent-1", messages, cwd="/work/agent", created_ms=ms(start), config_dir=moved
    )
    ctx = _ctx(home, CURSOR_CONFIG_DIR=str(moved))
    [info] = cursor.scan(ctx)
    assert (info.client, info.session_id, info.project) == ("cursor", "agent-1", "/work/agent")
    assert info.first_ts == iso(start)
    got = cursor.turns(info, ctx)
    assert [(t.role, t.content) for t in got] == turns  # a repeated message keeps its place
    assert [(t.timestamp, t.native_id) for t in got] == [("", "")] * 3
    assert ctx.skipped == []
    ids = ["ab" * 32, "cd" * 32]
    # Fields of wire types 0, 1 and 5, and a length-delimited one of another size, are skipped.
    extra = b"\x10\x05\x1a\x02hi\x11" + b"\x00" * 8 + b"\x1d" + b"\x00" * 4
    assert cursor.child_ids(protobuf_children(ids, extra=extra)) == ids
    assert cursor.child_ids(b"\x0b") is None  # wire type 3
    assert cursor.child_ids(b"\x0a\x20" + b"\x00" * 5) is None  # cut short


def test_cursor_agent_reads_a_long_chat_in_batches(home: Path) -> None:
    """More message ids than one statement binds: the turns come back in root order."""
    turns = [("user" if i % 2 == 0 else "assistant", f"turn {i}") for i in range(1201)]
    turns[1100] = turns[3]  # one blob, listed in the first batch and again in the third
    write_cursor_agent_store(home, "long", cursor_agent_messages(turns))
    ctx = _ctx(home)
    [info] = cursor.scan(ctx)
    assert _texts(info, ctx) == turns


def test_cursor_agent_store_removed_after_its_read_ends_no_scan(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cursor-agent deletes a chat while the scan reads it: the stores after it are
    still listed."""
    for agent, cwd in (("a1", "/work/a"), ("a2", "/work/b")):
        write_cursor_agent_store(home, agent, cursor_agent_messages(TURNS), cwd=cwd)
    read, removed = cursor._read, list[Path]()

    def read_then_remove(ctx: ScanContext, db: Path, reader: Any) -> Any:
        got = read(ctx, db, reader)
        if not removed:
            db.unlink()
            removed.append(db)
        return got

    monkeypatch.setattr(cursor, "_read", read_then_remove)
    ctx = _ctx(home)
    assert {i.session_id for i in cursor.scan(ctx)} == {"a1", "a2"}
    assert len(removed) == 1 and ctx.skipped == []


def test_cursor_agent_unwraps_user_query(home: Path) -> None:
    messages = [
        {"role": "user", "content": "<user_info>OS: linux</user_info>\nplain question"},
        *cursor_agent_messages([("user", "the real question"), ("assistant", "an answer")]),
    ]
    write_cursor_agent_store(home, "agent-2", messages)
    ctx = _ctx(home)
    [info] = cursor.scan(ctx)
    assert _texts(info, ctx) == [
        ("user", "plain question"),
        ("user", "the real question"),
        ("assistant", "an answer"),
    ]


def _unknown_gemini(home: Path) -> Path:
    path = home / ".gemini" / "tmp" / "app" / "chats" / "session-x.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"turns": []}), encoding="utf-8")
    return path


def _unknown_opencode(home: Path) -> Path:
    path = _oc_dir(home) / "opencode.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE session_v2 (id TEXT, name TEXT)")
        conn.execute("CREATE TABLE session_message (id TEXT)")
    return path


def _unknown_opencode_parts(home: Path) -> Path:
    """A 2.x store whose `session_part` has columns the turn read does not know: its 1.x
    copy of a session is not read in place of the newer one."""
    path = write_opencode_db(
        _oc_dir(home) / "opencode.db",
        v2=[oc_session("s", TURNS)],
        v1=[oc_session("s", TURNS)],
        parts=False,
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE session_part (id TEXT, body TEXT)")
    return path


def _unknown_vscode(home: Path) -> Path:
    return write_vscode_jsonl(vscode_user(home), "ws", "x", [{"kind": 1, "k": [], "v": {}}])


def _unknown_vscode_version(home: Path) -> Path:
    return write_vscode_json(vscode_user(home), "ws", "x", [], version=4)


def _unknown_vscode_kind(home: Path) -> Path:
    lines = [{"kind": 0, "v": vscode_state("x", [])}, {"kind": 4, "k": ["x"]}]
    return write_vscode_jsonl(vscode_user(home), "ws", "x", lines)


def _unknown_vscode_no_session(home: Path) -> Path:
    return write_vscode_json(vscode_user(home), "ws", "x", [], sessionId=None)


def _unknown_copilot(home: Path) -> Path:
    return write_copilot_cli_events(home, "x", [{"type": "tool.call", "id": "e1", "data": {}}])


def _unknown_cursor_store(home: Path) -> Path:
    path = vscode_user(home, "Cursor") / "globalStorage" / "state.vscdb"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
    return path


def _unknown_cursor_agent(home: Path) -> Path:
    return write_cursor_agent_store(home, "x", cursor_agent_messages(TURNS), root=b"\x0b")


@pytest.mark.parametrize(
    ("client_id", "write", "reason"),
    [
        ("gemini", _unknown_gemini, "unknown Gemini CLI session format"),
        ("opencode", _unknown_opencode, "unknown opencode database format"),
        ("opencode", _unknown_opencode_parts, "unknown opencode database format"),
        ("vscode", _unknown_vscode, "unknown VS Code chat session format"),
        ("vscode", _unknown_vscode_version, "unknown VS Code chat session format"),
        ("vscode", _unknown_vscode_kind, "unknown VS Code chat session format"),
        ("vscode", _unknown_vscode_no_session, "unknown VS Code chat session format"),
        ("copilot-cli", _unknown_copilot, "unknown Copilot CLI session format"),
        ("cursor", _unknown_cursor_store, "unknown Cursor store format"),
        ("cursor", _unknown_cursor_agent, "unknown cursor-agent store format"),
    ],
)
def test_unknown_format_is_skipped_naming_the_file(
    home: Path, client_id: str, write: Any, reason: str
) -> None:
    path = write(home)
    write_claude_session(home, "fine", TURNS)
    ctx = _ctx(home)
    found = scan_sessions(ctx, [client_id, "claude-code"])
    assert [i.session_id for i in found] == ["fine"]
    assert [(s.path, s.reason) for s in ctx.skipped] == [(path, reason)]


def test_a_root_that_cannot_be_entered_skips_only_its_client(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a client's root raising on stat (Python 3.12's `is_dir` re-raises
    EACCES) ends the scan: the other clients are still read and the root is named."""
    write_claude_session(home, "fine", TURNS)
    write_codex_session(home, "x1", TURNS)
    codex_root = home / ".codex" / "sessions"
    is_dir = Path.is_dir

    def refusing(self: Path) -> bool:
        if self == codex_root:
            raise PermissionError(13, "Permission denied", str(self))
        return is_dir(self)

    monkeypatch.setattr(Path, "is_dir", refusing)
    ctx = _ctx(home)
    found = scan_sessions(ctx, ["codex", "claude-code"])
    assert [i.session_id for i in found] == ["fine"]
    assert [(s.path, s.reason) for s in ctx.skipped] == [
        (codex_root, "cannot read: PermissionError")
    ]


def test_client_ids_are_install_ids_or_copilot_cli() -> None:
    """The ids `--client` takes and `metadata.source` carries are the ids `loom install`
    and the token clients already use, so one tool has one name."""
    assert CLIENT_IDS == (
        "claude-code",
        "codex",
        "gemini",
        "opencode",
        "vscode",
        "copilot-cli",
        "cursor",
    )
    assert all(c in CONFIG_PATHS or c == "copilot-cli" for c in CLIENT_IDS)
    assert len({client(c).label for c in CLIENT_IDS}) == len(CLIENT_IDS)
    assert {c for c in CLIENT_IDS if client(c).plugin} == {"claude-code", "codex"}
