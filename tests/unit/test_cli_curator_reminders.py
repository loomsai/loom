"""`loom curator reminders` (the Python SDK's command): it prints the `namespace.register`
row that names a namespace's reminder inbox, or clears it, and sends the row only with
`--apply`, with the stored owner and tags."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from tests.unit.cli_notes import NOTED, NOTES

# What `namespace.get` answers for a registered namespace: the command sends the owner
# and the tags back, and leaves every other setting to the stored row.
STORED_ROW: dict[str, Any] = {
    "found": True,
    "namespace": "support",
    "owner_email": "owner@example.com",
    "description": "what support knows",
    "tags": ["billing", "auto-registered"],
    "visibility": "public",
    "curator_mode": "findings",
    "budget_alert_inbox": "support-budget",
    "reminder_inbox": "",
}
# Every field the command sends; the rest of a body is the SDK's identity fields.
SENT = ("org", "namespace", "owner_email", "tags", "reminder_inbox")


class _Registry:
    """A server that answers `namespace.get` with one row and keeps what each
    `namespace.register` sent. The answer of a register carries the keys of `noted`."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.noted: dict[str, Any] = {}
        self.calls: list[str] = []
        self.registered: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.calls.append(op)
        if op == "namespace.get":
            return httpx.Response(200, json=self.row)
        assert op == "namespace.register", op
        self.registered.append(json.loads(request.content))
        answer = {"registered": True, "namespace": "support", **self.noted}
        return httpx.Response(200, json=answer)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Registry:
    registry = _Registry(STORED_ROW)
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-admin-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(registry)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return registry


def _reminders(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["curator", "reminders", "--namespace", "support", "--org", "acme", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _printed_row(out: str) -> tuple[dict[str, Any], str]:
    """The row the command printed, and the line it ends with."""
    body, _, last = out.rstrip("\n").rpartition("\n")
    return json.loads(body), last


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_without_apply_nothing_is_sent(
    wire: _Registry, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    """Fails when the command writes the setting on a run that only asked to see it."""
    code, out, err = _reminders(capsys, "--inbox", "support-reviews", *flags)
    assert (code, err) == (0, "")
    row, last = _printed_row(out)
    assert row == {
        "org": "acme",
        "namespace": "support",
        "owner_email": "owner@example.com",
        "tags": ["billing", "auto-registered"],
        "reminder_inbox": "support-reviews",
    }
    assert last == "dry run: nothing was sent; re-run with --apply to send it"
    # The row was read and nothing was written.
    assert wire.calls == ["namespace.get"]


def test_set_sends_the_stored_owner_and_tags(
    wire: _Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the register replaces the namespace's owner or tags with a default, or
    sends another setting, which the server would then overwrite."""
    code, out, err = _reminders(capsys, "--inbox", "support-reviews", "--apply")
    assert (code, err) == (0, "")
    row, last = _printed_row(out)
    assert last == "sent: reminders go to inbox support-reviews"
    assert wire.calls == ["namespace.get", "namespace.register"]
    (sent,) = wire.registered
    # What was sent is the row that was printed: the stored owner and tags, and the inbox.
    assert {k: sent[k] for k in SENT} == row
    assert (sent["owner_email"], sent["tags"]) == (STORED_ROW["owner_email"], STORED_ROW["tags"])
    assert sent["reminder_inbox"] == "support-reviews"
    # No other setting of the stored row is sent, so the server keeps each one.
    others = {"description", "visibility", "curator_mode", "budget_alert_inbox", "kind", "active"}
    assert not others & set(sent)


def test_off_clears_the_inbox(wire: _Registry, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when `--off` omits the field, which keeps the stored inbox, instead of
    sending the empty name that clears it."""
    wire.row = {**STORED_ROW, "reminder_inbox": "support-reviews"}
    code, out, err = _reminders(capsys, "--off", "--apply")
    assert (code, err) == (0, "")
    row, last = _printed_row(out)
    assert last == "sent: reminders are off"
    assert row["reminder_inbox"] == ""
    (sent,) = wire.registered
    assert sent["reminder_inbox"] == ""


def test_reminders_prints_the_notes_of_the_write(
    wire: _Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the answer of the register is dropped, so what it says the server did
    not apply or could not read is not printed; when the notes change what is printed on
    standard output; when the notes of the read, which is not printed, are printed; or
    when a dry run, which sends nothing, prints a note."""
    plain = _reminders(capsys, "--inbox", "support-reviews", "--apply")
    wire.row = {**STORED_ROW, "degraded": ["the read"]}
    wire.noted = NOTED
    assert _reminders(capsys, "--inbox", "support-reviews", "--apply") == (0, plain[1], NOTES)
    code, _, err = _reminders(capsys, "--inbox", "support-reviews")
    assert (code, err) == (0, "")
    assert len(wire.registered) == 2


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (("--inbox", "support-reviews"), "sent: reminders go to inbox support-reviews"),
        (("--off",), "sent: reminders are off"),
    ],
)
def test_reminders_exits_1_when_the_server_did_not_apply_the_inbox(
    wire: _Registry, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...], said: str
) -> None:
    """Fails when a server that answers 200 and names `reminder_inbox` among the fields
    it did not apply is reported as a success: the command would say where reminders go
    on a namespace whose inbox did not change. The `sent:` line stays: it says what was
    sent."""
    wire.noted = {"ignored_args": ["reminder_inbox"]}
    code, out, err = _reminders(capsys, *flags, "--apply")
    assert (code, err) == (1, "not applied by the server: reminder_inbox\n")
    assert _printed_row(out)[1] == said


def test_inbox_and_off_together_are_refused(
    wire: _Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command takes both, or neither, and guesses which was meant, or
    takes a blank inbox name, which the server reads as off; a namespace with no row is
    an error and nothing is sent."""
    for args in (["--inbox", "support-reviews", "--off"], [], ["--inbox", ""], ["--inbox=  "]):
        with pytest.raises(SystemExit) as refused:
            cli.main(["curator", "reminders", "--namespace", "support", *args, "--apply"])
        assert refused.value.code == 2
    assert wire.calls == []
    assert "argument --inbox: name an inbox, or pass --off" in capsys.readouterr().err
    wire.row = {"found": False, "namespace": "support"}
    code, out, err = _reminders(capsys, "--inbox", "support-reviews", "--apply")
    assert (code, out) == (1, "")
    assert err == "loom curator: namespace 'support' is not registered\n"
    assert wire.calls == ["namespace.get"]


def test_the_help_says_what_the_inbox_receives_and_who_reads_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an admin who names the inbox from the terminal is not told that its
    readers see which accounts should act, reads the reminder as part of the
    curator's pass, or is not told how the reminder is read and closed."""
    with pytest.raises(SystemExit) as shown:
        cli.main(["curator", "reminders", "--help"])
    assert shown.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "how much in the namespace waits for a person and which accounts should act" in said
    assert "The inbox receives the namespace's weekly reminder" in said
    assert "everyone who reads that inbox reads the reminder" in said
    assert "does not depend on the curator's mode" in said
    # The reminder is a task: the help names the commands that read and close it.
    assert "loom tasks show" in said and "loom tasks dismiss" in said
    # The group's line in `loom --help` names the command.
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "name its reminders inbox" in " ".join(capsys.readouterr().out.split())
