"""A plugin eval case's scaffold script gives its session a saved credential and
the files its conversation names (in a git checkout, for a case whose session needs a
repository), starts no session where a server answers, and replaces no credential it did
not write.

A run executes a case's `context.scaffold_script` in the run's empty workspace
before the session starts, with `HOME` set to the run's temporary home and an
environment of `PATH`, `HOME`, `TMPDIR` and a few constants
(https://code.claude.com/docs/en/plugin-evals#seed-the-workspace-or-conversation).
The plugin's hooks run in that session and can reach any host
(https://code.claude.com/docs/en/plugin-evals#how-runs-are-isolated): with no
saved credential the session-start hook tries a sign-up and tells the model that
there is none, and with one the hooks send to their default address. These tests
run the scripts as a run does, on a port of their own.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "integrations" / "claude-code-plugin"
EVALS = PLUGIN / "evals"
SESSION_SCRIPT = EVALS / "session.sh"
# The variable that names the address the shared script checks, for a test.
ADDRESS_VARIABLE = "SCAFFOLD_SERVER_ADDRESS"
ALERT_CASE = "sre_alert_investigation"
MODEL = "bench/skill_eval/tasks/fixtures/sre_case_4711_model.json"
# The two files under `.loom` in a person's home that hold a token, each with a
# saved one. The plugin reads `token` in the first before the second.
SAVED = {
    "config.json": '{"server_url": "http://localhost:7777", "token": "saved"}\n',
    "token": "saved\n",
}


def _scripts() -> dict[str, Path]:
    """Each case's scaffold script, by the case directory's name."""
    scripts = {}
    for case_yaml in sorted(EVALS.rglob("case.yaml")):
        declared = yaml.safe_load(case_yaml.read_text(encoding="utf-8"))
        scripts[case_yaml.parent.name] = case_yaml.parent / declared["context"]["scaffold_script"]
    return scripts


_SCRIPTS = _scripts()


@pytest.fixture
def port() -> Iterator[socket.socket]:
    """A bound socket that does not listen: a connection to it is refused, and no
    other process can take the port while the test runs."""
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        yield bound


def _run(
    script: Path, tmp_path: Path, port: socket.socket
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """The script's result, the run's home and its workspace."""
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir(exist_ok=True)
    workspace.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "TERM": "dumb",
        ADDRESS_VARIABLE: f"127.0.0.1:{port.getsockname()[1]}",
    }
    done = subprocess.run(
        ["bash", str(script)],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done, home, workspace


def _files(directory: Path) -> set[str]:
    """The files under `directory`, a git repository's own left out: a script may make
    the workspace a checkout."""
    return {
        rel.as_posix()
        for p in directory.rglob("*")
        if p.is_file() and ".git" not in (rel := p.relative_to(directory)).parts
    }


def test_every_case_has_a_scaffold_script() -> None:
    """Fails when the cases below are an empty list and so check nothing."""
    assert ALERT_CASE in _SCRIPTS and len(_SCRIPTS) >= 4


@pytest.mark.parametrize("case", sorted(_SCRIPTS))
def test_a_scaffold_script_saves_a_placeholder_credential(
    case: str, tmp_path: Path, port: socket.socket
) -> None:
    """Fails when the session starts with no saved token (the session-start hook
    then tries a sign-up and prints its no-credential notice), and when the token
    has the shape of a credential."""
    done, home, _ = _run(_SCRIPTS[case], tmp_path, port)
    assert done.returncode == 0, done.stderr
    assert _files(home) == {".loom/config.json"}
    token = json.loads((home / ".loom" / "config.json").read_text(encoding="utf-8"))["token"]
    assert re.fullmatch(r"[a-z]+", token), "the placeholder is one plain word"


@pytest.mark.parametrize("case", sorted(_SCRIPTS))
def test_a_scaffold_script_puts_only_the_file_its_prompt_names_in_the_workspace(
    case: str, tmp_path: Path, port: socket.socket
) -> None:
    """Fails when the alert case's model is missing or differs from the bench
    file, so the model under test looks for a file that is not there, and when a
    script leaves a file in a workspace that its case's prompt and prior turns do
    not name."""
    done, _, workspace = _run(_SCRIPTS[case], tmp_path, port)
    assert done.returncode == 0, done.stderr
    if case != ALERT_CASE:
        case_dir = _SCRIPTS[case].parent
        named = "".join(
            path.read_text(encoding="utf-8")
            for path in (case_dir / "prompt.md", case_dir / "history.jsonl")
            if path.is_file()
        )
        unnamed = sorted(f for f in _files(workspace) if f not in named)
        assert not unnamed, f"files no turn of {case} names: {unnamed}"
        return
    assert MODEL in (_SCRIPTS[case].parent / "prompt.md").read_text(encoding="utf-8")
    assert _files(workspace) == {MODEL}
    assert (workspace / MODEL).read_bytes() == (ROOT / MODEL).read_bytes()


@pytest.mark.parametrize("case", sorted(_SCRIPTS))
def test_a_scaffold_script_refuses_where_a_server_answers(
    case: str, tmp_path: Path, port: socket.socket
) -> None:
    """Fails when a script goes on while something accepts connections at the
    address it checks: the hooks would send the session's prompts to that server."""
    port.listen()
    done, home, workspace = _run(_SCRIPTS[case], tmp_path, port)
    assert done.returncode != 0
    assert f"127.0.0.1:{port.getsockname()[1]}" in done.stderr
    assert _files(home) == set() and _files(workspace) == set()


@pytest.mark.parametrize("name", sorted(SAVED))
@pytest.mark.parametrize("case", sorted(_SCRIPTS))
def test_a_scaffold_script_keeps_a_credential_it_did_not_write(
    case: str, name: str, tmp_path: Path, port: socket.socket
) -> None:
    """Fails when a script run by hand, where `HOME` is a person's own, replaces
    a saved `config.json` (for a machine that signed itself up, the only copy of
    its token) or writes one beside a saved token file: the hooks and the Loom
    tools would send the placeholder, which they read before that file."""
    saved = tmp_path / "home" / ".loom" / name
    saved.parent.mkdir(parents=True)
    saved.write_text(SAVED[name], encoding="utf-8")
    done, home, workspace = _run(_SCRIPTS[case], tmp_path, port)
    assert done.returncode != 0
    assert str(saved) in done.stderr
    assert saved.read_text(encoding="utf-8") == SAVED[name]
    assert _files(home) == {f".loom/{name}"} and _files(workspace) == set()


@pytest.mark.parametrize("case", sorted(_SCRIPTS))
def test_a_scaffold_script_runs_again_in_the_home_it_wrote(
    case: str, tmp_path: Path, port: socket.socket
) -> None:
    """Fails when a script refuses the placeholder a run before it saved: a home
    that holds only that line is a run's."""
    first, home, _ = _run(_SCRIPTS[case], tmp_path, port)
    written = (home / ".loom" / "config.json").read_bytes()
    again, _, _ = _run(_SCRIPTS[case], tmp_path, port)
    assert first.returncode == 0 and again.returncode == 0, first.stderr + again.stderr
    assert (home / ".loom" / "config.json").read_bytes() == written


def test_the_address_checked_by_default_is_where_the_hooks_send_a_session() -> None:
    """Fails when the plugin's default server address moves and the shared script
    still checks the old one: a run would start where a server answers."""
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    served = re.search(r"https?://([^/}]+)", manifest["userConfig"]["server_url"]["default"])
    checked = re.search(
        rf"\$\{{{ADDRESS_VARIABLE}:-([^}}]+)\}}", SESSION_SCRIPT.read_text(encoding="utf-8")
    )
    assert served and checked
    assert checked.group(1) == served.group(1)
