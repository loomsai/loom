"""`loom questions` against a live Loom: a service run asks, and the command lists the
question, prints it, answers it by the 8 characters `list` printed, and dismisses one.

Pins: without `--namespace`, the command lists and shows a question of the namespace the
person's token names; an answer given at a terminal is recorded as answered in a terminal
(`cli`), one given with the command's output piped as answered by an agent's shell
(`agent_http`); a dismissed question records no decision and the asker's poll reads
`dismissed`; a viewer of the question's namespace who answers or dismisses it exits 1
naming the writer role, and the question stays open. The terminal is a pseudo-terminal
holding the command's standard input and output.

The viewer's case needs a server that enforces auth (LOOM_AUTH_REQUIRED=true): without
it every caller may write.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pty
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import (  # noqa: E402
    auth_on,
    letters_id,
    past_rate_limit,
    unique_org,
)

pytestmark = pytest.mark.asyncio

NS = "asking-cli"
OPTIONS = [
    {"id": "pin", "label": "Pin the runner image by digest", "why": "it drifted twice"},
    {"id": "float", "label": "Float on the latest tag", "why": "fewer bumps"},
]


class _Space:
    """One org: a service account that asks, a person who answers from the CLI, and one
    who only views the namespace."""

    def __init__(self, url: str, org: str, asker: str, person: str, viewer: str) -> None:
        self.url, self.org, self.asker, self.person = url, org, asker, person
        self.viewer = viewer

    async def call(self, op: str, token: str = "", **body: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token or self.asker}"}
        async with httpx.AsyncClient(base_url=self.url, timeout=60.0, trust_env=False) as c:
            r = await past_rate_limit(
                lambda: c.post(
                    f"/v1/{op}",
                    json={"org": self.org, "namespace": NS, "agent": "ci-agent", **body},
                    headers=headers,
                )
            )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        return dict(r.json())

    async def ask(self) -> tuple[dict[str, Any], str]:
        """A question a fresh service run asks, and its text."""
        begun = await self.call("run.begin", goal="Pin the CI runner image", environment="sdk")
        question = f"Which runner image does the deploy job use? {letters_id()}"
        asked = await self.call(
            "question.ask",
            run_id=begun["run_id"],
            question=question,
            options=OPTIONS,
            recommended="pin",
            recommended_reason="The image drifted twice this month.",
        )
        assert asked["status"] == "open", asked
        return asked, question

    async def poll(self, asked: dict[str, Any]) -> dict[str, Any]:
        return await self.call("question.ask", question_id=asked["question_id"], to=asked["inbox"])

    async def decisions(self, question: str) -> list[dict[str, Any]]:
        # Every agent's decisions: the answer's is the command's.
        found = await self.call(
            "decision.precedents", agent="*", query=question, category="question", top_k=25
        )
        return [p for p in found["precedents"] if p["scenario"] == question]

    async def decision(self, question: str) -> dict[str, Any]:
        """The decision an answer to `question` recorded, once a search finds it."""
        (found,) = await eventually(
            lambda: self.decisions(question), description="the answer's decision is found"
        )
        return found

    def argv(self, *words: str, named: bool = True) -> list[str]:
        """`loom questions <words>` in this org; `named`: with `--namespace NS`, else on
        the namespaces the token reads."""
        namespace = ["--namespace", NS] if named else []
        return ["questions", *words, *namespace, "--org", self.org, "--server", self.url]


@pytest.fixture
def space(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> _Space:
    org = unique_org("questions-cli")
    asker = mint_test_token(org=org, namespaces=[NS], roles=["writer"], subject="ci-runner")
    person = mint_test_token(
        org=org,
        namespaces=[NS],
        roles=["writer"],
        subject="maya@loom.test",
        is_service_account=False,
    )
    viewer = mint_test_token(
        org=org,
        namespaces=[NS],
        roles=["viewer"],
        subject="lee@loom.test",
        is_service_account=False,
    )
    # The command runs as the person, outside any agent's shell, with no stored session.
    from loom.cli_person import AGENT_MARKERS

    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN", "LOOM_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", person)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    return _Space(control_plane_url, org, asker, person, viewer)


@contextlib.contextmanager
def _terminal(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Standard input and output on a pseudo-terminal; yields, once the block ends, what
    the command printed there."""
    main, sub = pty.openpty()
    stdin = os.fdopen(os.dup(sub), "r")
    stdout = os.fdopen(sub, "w")
    printed: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(sys, "stdin", stdin)
        m.setattr(sys, "stdout", stdout)
        try:
            yield printed
        finally:
            stdout.flush()
            os.set_blocking(main, False)
            with contextlib.suppress(BlockingIOError):
                printed.append(os.read(main, 65536).decode())
            stdin.close()
            stdout.close()
            os.close(main)


async def _loom(argv: list[str]) -> int:
    from loom import cli

    return await asyncio.to_thread(cli.main, argv, "loom")


async def test_an_answer_at_a_terminal_is_recorded_as_given_in_a_terminal(
    space: _Space, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked, question = await space.ask()
    short = asked["question_id"][:8]

    assert await _loom(space.argv()) == 0
    listed = capsys.readouterr().out
    assert short in listed and "For anyone" in listed, listed

    assert await _loom(space.argv("show", short)) == 0
    shown = capsys.readouterr().out.splitlines()
    assert "  1. [pin] Pin the runner image by digest (recommended)" in shown, shown
    assert f"Answer: loom questions answer {short}" in shown[-1], shown

    with _terminal(monkeypatch) as printed:
        code = await _loom(space.argv("answer", short, "1", "--note", "It drifted."))
    assert code == 0, printed
    assert f"Answered {short}: Pin the runner image by digest." in "".join(printed), printed

    polled = await space.poll(asked)
    assert polled["status"] == "answered", polled
    answer = polled["answer"]
    assert (answer["choice"], answer["answered_via"], answer["note"]) == (
        "pin",
        "cli",
        "It drifted.",
    ), answer
    assert (await space.decision(question))["answered_via"] == "cli"

    # The id `list` printed still reaches it once it is answered: a second answer is
    # refused with the decision it already is.
    assert await _loom(space.argv("answer", short, "float")) == 1
    refused = capsys.readouterr().err
    assert refused.startswith("Already answered: decision "), refused
    assert await _loom(space.argv("show", short)) == 0
    assert "Status: answered" in capsys.readouterr().out


async def test_without_namespace_the_command_reads_the_namespaces_of_the_token(
    space: _Space, capsys: pytest.CaptureFixture[str]
) -> None:
    # The person's token names NS: `namespace.list_mine` lists it, and the reads go from
    # it, the short id's included.
    asked, _ = await space.ask()
    short = asked["question_id"][:8]
    assert await _loom(space.argv(named=False)) == 0
    listed = capsys.readouterr().out
    assert f"\n{short}  " in listed and asked["inbox"] in listed, listed
    assert await _loom(space.argv("show", short, named=False)) == 0
    shown = capsys.readouterr().out.splitlines()
    assert "  1. [pin] Pin the runner image by digest (recommended)" in shown, shown
    assert any(row.startswith("Status: open, asked ") for row in shown), shown


async def test_an_answer_with_its_output_piped_is_recorded_as_an_agents(
    space: _Space, capsys: pytest.CaptureFixture[str]
) -> None:
    asked, question = await space.ask()
    assert await _loom(space.argv("answer", asked["question_id"][:8], "recommended")) == 0
    assert capsys.readouterr().out.startswith("Answered ")
    answer = (await space.poll(asked))["answer"]
    assert (answer["choice"], answer["answered_via"]) == ("pin", "agent_http"), answer
    assert (await space.decision(question))["answered_via"] == "agent_http"


async def test_a_dismissed_question_records_no_decision(
    space: _Space, capsys: pytest.CaptureFixture[str]
) -> None:
    asked, question = await space.ask()
    short = asked["question_id"][:8]
    assert await _loom(space.argv("dismiss", short, "--reason", "Settled in review.")) == 0
    assert capsys.readouterr().out == f"Dismissed {short}.\n"
    assert (await space.poll(asked))["status"] == "dismissed"
    # Nothing waits for an answer, and none is recorded.
    assert await _loom(space.argv("answer", short, "pin")) == 1
    assert capsys.readouterr().err == "This question was dismissed.\n"
    assert await space.decisions(question) == []
    assert await _loom(space.argv("dismiss", short)) == 1
    assert capsys.readouterr().err == "This question is already dismissed.\n"


async def test_a_viewer_of_the_namespace_is_told_answering_needs_the_writer_role(
    space: _Space, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if not await auth_on(space.url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    asked, question = await space.ask()
    short = asked["question_id"][:8]
    monkeypatch.setenv("LOOM_API_KEY", space.viewer)

    # The viewer lists and reads it, and the id it printed reaches it.
    assert await _loom(space.argv()) == 0
    assert short in capsys.readouterr().out
    assert await _loom(space.argv("answer", short, "pin")) == 1
    assert capsys.readouterr().err == f"Answering needs the writer role on {NS}.\n"
    assert await _loom(space.argv("dismiss", short)) == 1
    assert capsys.readouterr().err == f"Dismissing needs the writer role on {NS}.\n"

    assert (await space.poll(asked))["status"] == "open"
    assert await space.decisions(question) == []
