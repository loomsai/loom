"""`loom parity run` against a fake server: the report the bench harness writes, the exit
code from the thresholds, one row per principal, read-only tokens before any query, read
ops alone with no model option or client, no stored sign-in and no unnamed server, the
default token in a command's order, a token value refused, a field not applied, `--json`,
the help, and the one-query fixture the command census runs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from bench import baseline_replay
from server.knowledge.api.models_knowledge import KnowledgeGetOutput, KnowledgeSearchOutput
from tests.unit.login_session import TOKEN_SOURCES, empty_home, sign_in, token_at
from tests.unit.parity_fake import FIXTURES, TOKENS, ParityServer

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://loom.example.test"
CENSUS = FIXTURES / "census"
SEARCH, GET, WHOAMI = "/v1/knowledge.search", "/v1/knowledge.get", "/v1/whoami"
MAPPED = [
    "--principal-token",
    "bot=env:BOT_TOKEN",
    "--principal-token",
    "person=env:PERSON_TOKEN",
    "--principal-token",
    "reference=env:REF_TOKEN",
]


def inputs(out: Path) -> list[str]:
    """The flags of a run over the shared fixture, as the harness takes them."""
    recording, id_map = str(FIXTURES / "recording.jsonl"), str(FIXTURES / "idmap.csv")
    return ["--recording", recording, "--map", id_map, *MAPPED, "--k", "3", "--out", str(out)]


def parity(out: Path, *extra: str) -> int:
    return cli.main(["parity", "run", *inputs(out), "--server", BASE, *extra])


def census(out: Path, *extra: str) -> int:
    """The census row's example: the one-query fixture under the default token."""
    recording, id_map = str(CENSUS / "recording.jsonl"), str(CENSUS / "idmap.csv")
    return cli.main(
        ["parity", "run", "--recording", recording, "--map", id_map, "--out", str(out), *extra]
    )


def report(out: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((out / "parity-report.json").read_text())
    return loaded


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ParityServer:
    """The fake server, on a machine whose home is `tmp_path` and holds no token."""
    empty_home(monkeypatch, tmp_path)
    monkeypatch.setattr("loom.credentials.CONFIG_FILE", tmp_path / ".loom" / "config.json")
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    return ParityServer().install(monkeypatch)


@pytest.fixture
def census_srv(srv: ParityServer) -> ParityServer:
    """The server answering every request with the census fixture's answer for its path."""
    answers = json.loads((CENSUS / "answers.json").read_text())

    def by_path(path: str, body: dict[str, Any], token: str) -> httpx.Response:
        # A route is keyed by its path, an op by its name.
        return httpx.Response(200, json=answers.get(path) or answers[path.removeprefix("/v1/")])

    srv.override = by_path
    return srv


def test_the_command_writes_the_report_the_harness_writes(
    srv: ParityServer, tmp_path: Path
) -> None:
    assert parity(tmp_path / "command") == 1
    assert baseline_replay.main([*inputs(tmp_path / "harness"), "--server", BASE]) == 1
    for name in ("parity-report.json", "parity-report.md"):
        command = (tmp_path / "command" / name).read_bytes()
        assert command == (tmp_path / "harness" / name).read_bytes(), name
    expected = (FIXTURES / "expected_report.json").read_bytes()
    assert (tmp_path / "command" / "parity-report.json").read_bytes() == expected


@pytest.mark.parametrize(
    ("classes", "code"), [((), 1), (("--classes", "semantic,all_words,chat_history"), 0)]
)
def test_the_exit_code_follows_the_thresholds(
    srv: ParityServer, tmp_path: Path, classes: tuple[str, ...], code: int
) -> None:
    assert parity(tmp_path, *classes) == code
    assert report(tmp_path)["verdict"] == ("pass" if code == 0 else "fail")


def test_two_principals_give_two_rows(srv: ParityServer, tmp_path: Path) -> None:
    parity(tmp_path)
    d = report(tmp_path)
    for phase in ("phase1", "phase2"):
        assert {row["principal"] for row in d[phase]} == {"bot", "person"}, phase
    mapped = {p["label"] for p in d["principals"] if p["token"] == "mapped"}
    assert {"bot", "person"} <= mapped


@pytest.mark.parametrize(("label", "var"), [("bot", "BOT_TOKEN"), ("person", "PERSON_TOKEN")])
def test_a_writer_token_on_either_label_refuses_before_any_query(
    srv: ParityServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    var: str,
) -> None:
    srv.answers["whoami"][TOKENS[var]]["roles"] = ["writer"]
    assert parity(tmp_path / "out") == 1
    assert set(srv.paths()) == {WHOAMI}
    assert f"principal '{label}' is refused: it holds the writer role" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_no_model_call(srv: ParityServer, tmp_path: Path) -> None:
    parity(tmp_path)
    assert set(srv.paths()) == {WHOAMI, GET, SEARCH}
    model_options = {"narrow_spans", "glossary", "live_sources", "synthesize", "answer"}
    for body in srv.sent(SEARCH):
        assert body["rerank"] == "none"
        assert not model_options & set(body)


def test_the_command_imports_no_server_bench_or_model_client() -> None:
    # `loom.cli` imports every command module, `loom.cli_parity` among them.
    probe = (
        "import json, sys; sys.path.insert(0, 'sdk/python'); import loom.cli; "
        "print(json.dumps(sorted({m.split('.')[0] for m in sys.modules})))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True
    )
    loaded = set(json.loads(out.stdout))
    assert "loom" in loaded
    assert not loaded & {"server", "bench", "openai", "anthropic", "clickhouse_connect"}


@pytest.mark.parametrize("signed_in", [BASE, "https://person@loom.example.test"])
def test_a_stored_sign_in_is_never_used(
    census_srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str], signed_in: str
) -> None:
    # Neither its server nor its token stands in for one the command was not given, and
    # one stored under an address no request goes to is not read either.
    sign_in(tmp_path, default=(signed_in, "person-session-token"))
    assert census(tmp_path / "out") == 2
    assert "parity: name the server with --server or LOOM_BASE_URL" in capsys.readouterr().err
    assert census(tmp_path / "out", "--server", BASE) == 2
    assert "no token for principal 'default'" in capsys.readouterr().err
    assert census_srv.requests == []
    assert not (tmp_path / "out").exists()


# Where a `loom` command finds a token that is no session; this command takes no --token.
SAVED = TOKEN_SOURCES[1:]


def saved_token(source: str) -> str:
    """The token a test saves in `source`, named after it."""
    return f"{source.replace(' ', '-')}-viewer-token"


@pytest.mark.parametrize("first", SAVED)
def test_the_default_token_is_read_in_a_commands_order(
    census_srv: ParityServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    # Every source from `first` on holds a token of its own, and `first`'s replays.
    for source in SAVED[SAVED.index(first) :]:
        _, env, _ = token_at(source, saved_token(source), tmp_path)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
    assert census(tmp_path / "out", "--server", BASE) == 0
    assert census_srv.tokens_checked() == [saved_token(first)]


def test_the_token_file_is_not_read_while_loom_api_key_file_is_set(
    census_srv: ParityServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token_at("token file", "file-viewer-token", tmp_path)
    monkeypatch.setenv("LOOM_API_KEY_FILE", str(tmp_path / "missing.tok"))
    assert census(tmp_path / "out", "--server", BASE) == 2
    assert "no token for principal 'default'" in capsys.readouterr().err
    assert census_srv.requests == []


def test_a_token_value_is_refused(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert parity(tmp_path / "out", "--principal-token", "bot=abc") == 2
    err = capsys.readouterr().err
    assert "LABEL=env:VAR, never the token itself" in err and "abc" not in err
    assert srv.requests == []


def test_a_field_not_applied_exits_1(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def unapplied(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path != SEARCH:
            return None
        answer = srv.answer(path, body, token).json()
        return httpx.Response(200, json={**answer, "ignored_args": ["known_as_of"]})

    srv.override = unapplied
    assert parity(tmp_path / "out") == 1
    err = capsys.readouterr().err
    assert "not applied by this server: known_as_of; try again after the upgrade" in err
    assert not (tmp_path / "out").exists()


def test_json_prints_the_report(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert parity(tmp_path, "--json") == 1
    assert capsys.readouterr().out == (tmp_path / "parity-report.json").read_text()


def test_help_names_the_ops(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["parity", "run", "--help"])
    assert e.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    for op in ("GET /v1/whoami", "knowledge.get", "knowledge.search"):
        assert op in text, op


def test_the_census_fixture_passes(
    census_srv: ParityServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "census-viewer-token")
    monkeypatch.setenv("LOOM_BASE_URL", BASE)
    assert census(tmp_path / "parity", "--json") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == report(tmp_path / "parity")
    assert printed["verdict"] == "pass"
    (covered,), (retrieved,) = printed["phase1"], printed["phase2"]
    assert (covered["principal"], covered["hits"], covered["present"]) == ("default", 1, 1)
    assert (retrieved["measured"], retrieved["recall"]) == (1, 1.0)
    assert census_srv.tokens_checked() == ["census-viewer-token"]
    answers = json.loads((CENSUS / "answers.json").read_text())
    KnowledgeGetOutput.model_validate(answers["knowledge.get"])
    KnowledgeSearchOutput.model_validate(answers["knowledge.search"])
