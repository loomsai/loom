"""`loom knowledge source worker-connect`: it prints where a person connects their own
account on each profile a person authorizes, and starts no connection."""

from __future__ import annotations

import argparse
import json
import shlex
from typing import Any

import pytest

from server.cli import knowledge_source as cli

WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10"
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://loom.test:7777/"]


def _digest(pair: str) -> str:
    return pair * 32


def _profile(pair: str, **over: Any) -> dict[str, Any]:
    return {
        "worker_id": WORKER,
        "profile_digest": _digest(pair),
        "approved_modes": ["live"],
        "approved_team_access": False,
        "enrollment_configured": True,
        "authorization": "person",
        "connect_url": "/library?namespace=docs&sources=open",
        "account_linked": False,
        "connection_id": None,
        "connection_generation": "0",
        **over,
    }


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", "worker-connect", *COMMON, "--token", "t", *argv])
    return int(args.func(args))


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The requests the command sends, each answered HTTP 200 with `posted.answer`."""

    class Server(list[dict[str, Any]]):
        answer: dict[str, Any] = {"status": "ok", "profiles": []}

    server = Server()
    monkeypatch.setattr(cli, "connect", lambda args: (args.token, "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "declares", lambda: True)

    def _post(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        server.append({"base": base, "op": op, "body": body})
        return 200, server.answer

    monkeypatch.setattr(cli, "post_op", _post)
    return server


def test_the_command_prints_each_connect_address_and_starts_nothing(
    posted: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command sends anything but the one accounts read (a connection is
    started in the browser that holds its cookie), prints a profile an operator
    provisions, or prints a relative address a person cannot open."""
    cursor = {"worker_id": WORKER, "profile_digest": _digest("c3")}
    absolute = "https://loom.example/library?namespace=docs&sources=open"
    posted.answer = {
        "status": "ok",
        "profiles": [
            _profile("a1"),
            _profile("b2", authorization="operator", connect_url=None),
            _profile("c3", connect_url=absolute, account_linked=True),
            # A server that names no authorization: an operator's, as the dashboard reads it.
            {k: v for k, v in _profile("d4").items() if k != "authorization"},
        ],
        "next_page": cursor,
    }
    assert _run(["--limit", "4"]) == 0
    assert posted == [
        {
            "base": "http://loom.test:7777/",
            "op": "knowledge.source.worker_accounts",
            "body": {"org": "acme", "namespace": "docs", "limit": 4},
        }
    ]
    out = capsys.readouterr()
    joined = "http://loom.test:7777/library?namespace=docs&sources=open"
    assert out.out.splitlines() == [
        f"{WORKER}\t{_digest('a1')}\tnot connected\t{joined}",
        f"{WORKER}\t{_digest('c3')}\tconnected\t{absolute}",
    ]
    assert out.err.splitlines() == [f"more: --after-json {shlex.quote(json.dumps(cursor))}"]


@pytest.mark.parametrize(
    ("server", "address"),
    [
        ("https://robot:s3cret@loom.example/", "https://loom.example/library"),
        ("https://robot:s3cret@loom.example/base?key=word", "https://loom.example/library"),
        # An address that cannot be shown: the answer's relative address alone.
        ("https://loom.example/@team", "/library"),
    ],
)
def test_a_connect_address_holds_no_credential_of_the_server_address(
    posted: Any, capsys: pytest.CaptureFixture[str], server: str, address: str
) -> None:
    """Fails when a connect address holds the `user:password@` or the query of the
    server address. The request still goes to the address as given."""
    posted.answer = {"status": "ok", "profiles": [_profile("a1")]}
    assert _run(["--server-url", server]) == 0
    assert posted[0]["base"] == server
    out = capsys.readouterr()
    assert out.out.splitlines() == [
        f"{WORKER}\t{_digest('a1')}\tnot connected\t{address}?namespace=docs&sources=open"
    ]
    assert not any(mark in out.out + out.err for mark in ("robot", "s3cret", "key=word", "@team"))


def test_a_page_with_no_such_profile_says_so(
    posted: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    posted.answer = {
        "status": "ok",
        "profiles": [_profile("b2", authorization="operator", connect_url=None)],
    }
    after = {"worker_id": WORKER, "profile_digest": _digest("a1")}
    assert _run(["--after-json", json.dumps(after)]) == 0
    assert posted[0]["body"] == {"org": "acme", "namespace": "docs", "after": after}
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.splitlines() == [
        "No profile on this page lets a person connect their own account."
    ]


@pytest.mark.parametrize("status", ["denied", "unavailable"])
def test_a_refusal_is_printed_as_the_other_worker_commands_print_it(
    posted: Any, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    posted.answer = {"status": status, "profiles": []}
    assert _run([]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.splitlines() == [f"knowledge.source.worker_accounts → {status}"]


def test_an_address_stays_on_its_line(posted: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when text of the answer can break the line or move the cursor."""
    posted.answer = {
        "status": "ok",
        "profiles": [_profile("a1", connect_url="/library?namespace=docs\n\x1b[2Jsources=open")],
    }
    assert _run([]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "\x1b" not in out


def test_the_help_names_the_op_it_reads_and_how_a_call_declares(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        _run(["-h"])
    text = " ".join(capsys.readouterr().out.split())
    assert "knowledge.source.worker_accounts" in text
    assert "knowledge.source.worker_connect" not in text
    assert "LOOM_SESSION_PROTECTION=v1" in text
