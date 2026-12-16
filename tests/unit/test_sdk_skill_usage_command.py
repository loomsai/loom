"""`loom skill usage`, against the handler.

The command prints the server's sentences and the numbers under them. These tests fail
when it writes a sentence of its own for a count, sends a window or `by_subject` nobody
asked for, names a principal in a report that did not ask who fetched, prints a refused
`--by-subject` as a report, names a read with no subject in other words than the
dashboard's, or exits 0 on a server that does not serve the op.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_skill_usage

from server.auth.jwt import AuthInfo
from server.core.errors import LoomServerError
from server.core.paths import REPO_ROOT
from server.identity.api.models_skills import SkillUsageInput
from server.identity.app import skill_usage
from server.identity.app.skill_usage import handle_skill_usage
from server.observability.consumer import CLI_INSPECT_CONSUMER
from server.settings import settings
from tests.unit import skill_store
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills

WRITER = principal("writer", subject="alice@example.com", service_account=False)
ADMIN = principal("admin", subject="bob@example.com", service_account=False)
NOW = datetime(2030, 3, 1, 12, 0, 0)
A = "a" * 64
REPORT = (
    "Counts cover the last 30 days and are lower bounds: the request ledger can drop a "
    "row, so each number reads as at least that many. Loom does not record which "
    "sessions were shown the listing: a fetch counts a session that asked for the "
    "skill's text. A session's listing can carry 1 skill of this namespace: it takes "
    "one skill of each namespace in turn, each namespace's by name."
)


class _Server:
    """A deployment that serves `skill.usage` to `caller`, or does not serve it."""

    def __init__(self, store: Skills) -> None:
        self.store = store
        self.caller: AuthInfo = WRITER
        self.serves = True
        # The keys the answer carries beside its fields.
        self.noted: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            ops = [{"name": "skill.usage", "required_role": "VIEWER"}] if self.serves else []
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        assert op == "skill.usage", op
        self.calls.append(body)
        try:
            with acting_as(self.caller):
                answer = await handle_skill_usage(SkillUsageInput(**body))
        except LoomServerError as refused:
            return httpx.Response(refused.status_code, json={"detail": refused.to_detail()})
        return httpx.Response(200, json={**json.loads(answer.model_dump_json()), **self.noted})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "retention_agent_events_days", 0)
    store = skill_store.install(monkeypatch)
    # Revision 1 published ten days ago: two sessions of one principal fetched it, and
    # a command that shows a skill looked at it once.
    store.add("runbook", 1, "save", 1, A, at=NOW - timedelta(days=11), description="How we deploy.")
    store.add(
        "runbook", 2, "publish", 1, A, at=NOW - timedelta(days=10), description="How we deploy."
    )
    for session, days in (("s1", 3), ("s2", 2)):
        store.fetched(A, NOW - timedelta(days=days), session_id=session, subject="sa:deploy-bot")
    store.fetched(
        A,
        NOW - timedelta(days=1),
        subject="carol@example.com",
        consumer=CLI_INSPECT_CONSUMER,
        transport="http",
    )
    wire = _Server(store)
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _asked(body: dict[str, Any]) -> dict[str, Any]:
    """What a request asked of the op, without the caller's identity fields."""
    return {k: body[k] for k in ("namespace", "name", "days", "by_subject") if k in body}


def _run(*argv: str) -> int:
    """`loom skill usage` under the org that holds the skills."""
    return cli.main(["skill", "usage", *argv, "--org", ORG])


def test_usage_prints_the_servers_sentences_over_the_numbers(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the report's or the skill's sentence is not the server's, a look is
    counted as a fetch, or the request carries a window or `by_subject` nobody asked."""
    assert _run(NAMESPACE) == 0
    assert capsys.readouterr().out == (
        f"{REPORT}\n"
        "\n"
        f"{NAMESPACE}/runbook  revision 1 is published\n"
        "  Revision 1 was fetched by at least 2 sessions of at least 1 principal in the "
        "last 30 days.\n"
        "  revision 1  sessions >= 2  principals >= 1  last fetched 2030-02-27T12:00:00  "
        "looks 1\n"
    )
    assert [_asked(body) for body in server.calls] == [{"namespace": NAMESPACE, "name": ""}]


def test_usage_prints_the_servers_notes_on_standard_error(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the report is printed without what the answer says the server did not
    apply or could not read, when the notes change the report, or when `--json`, whose
    answer holds both keys, prints them a second time."""
    assert _run(NAMESPACE) == 0
    plain = capsys.readouterr()
    server.noted = NOTED
    assert _run(NAMESPACE) == 0
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == (plain.out, NOTES)
    assert _run(NAMESPACE, "--json") == 0
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    assert printed.err == "" and {name: answer[name] for name in NOTED} == NOTED


def test_usage_names_one_skill_and_its_window(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `<namespace>/<name>` is not split at the last slash, `--days` is not
    sent, or a name the namespace does not hold prints a skill."""
    assert _run(f"{NAMESPACE}/runbook", "--days", "7", "--json") == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["window_days"] == 7
    assert [s["name"] for s in answer["skills"]] == ["runbook"]
    assert _asked(server.calls[0]) == {"namespace": NAMESPACE, "name": "runbook", "days": 7}

    assert _run(f"{NAMESPACE}/absent") == 0
    assert capsys.readouterr().out.endswith("\n\nno skill to report\n")


def test_who_fetched_is_printed_for_an_administrator_alone(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a report that did not ask names a principal, when a writer's
    `--by-subject` prints a report, or when an administrator's lacks who fetched, over
    which transport and under which consumer."""
    assert _run(NAMESPACE) == 0
    assert "deploy-bot" not in capsys.readouterr().out

    assert _run(NAMESPACE, "--by-subject") == 1
    printed = capsys.readouterr()
    assert "it needs admin on 'shop'" in printed.err and printed.out == ""

    server.caller = ADMIN
    assert _run(NAMESPACE, "--by-subject") == 0
    assert capsys.readouterr().out.endswith(
        "  who fetched:\n"
        "    carol@example.com fetched revision 1 between 2030-02-28T12:00:00 and "
        "2030-02-28T12:00:00, over HTTP (the command, an SDK or a job), as "
        f"{CLI_INSPECT_CONSUMER}\n"
        "    sa:deploy-bot fetched revision 1 between 2030-02-26T12:00:00 and "
        "2030-02-27T12:00:00, over MCP, as user\n"
    )
    assert _asked(server.calls[-1]) == {"namespace": NAMESPACE, "name": "", "by_subject": True}


def test_a_read_with_no_subject_is_named_as_the_dashboard_names_it(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a read that carries no subject, as one made with sign-in off does, is
    printed in other words than the dashboard's."""
    server.store.fetched(A, NOW - timedelta(hours=6), session_id="s3")
    server.caller = ADMIN
    assert _run(NAMESPACE, "--by-subject") == 0
    assert (
        "    no sign-in fetched revision 1 between 2030-03-01T06:00:00 and "
        "2030-03-01T06:00:00, over MCP, as user\n"
    ) in capsys.readouterr().out
    page = (REPO_ROOT / "frontend/src/views/skills/FetchesTab.tsx").read_text(encoding="utf-8")
    assert f'{{s.subject || "{cli_skill_usage.NO_SUBJECT}"}}' in page


def test_usage_on_a_server_without_the_op_exits_2(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server that does not serve the op is asked, or the run exits 0."""
    server.serves = False
    assert _run(NAMESPACE) == 2
    printed = capsys.readouterr()
    assert "loom skill usage: this server does not serve skill.usage" in printed.err
    assert printed.out == "" and server.calls == []
