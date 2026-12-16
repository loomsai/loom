"""docs/guides/post-task-results.md and its receiver, examples/task_result_receiver.py.

The guide embeds the receiver whole and prints the notice Loom sends; the receiver
verifies what Loom signs, posts only for the issue addresses the guide lists, and
queues an event Loom announces twice once (`test_examples_smoke.py` drives its posts).
"""

from __future__ import annotations

import base64
import functools
import http.client
import json
import logging
import re
import threading
import time
from contextlib import closing
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
import pytest

from server.core.webhooks import secret_bytes, signed_headers
from server.tasks.api.models_task import InboxPayload, InboxRegisterInput
from server.tasks.store.rows import TaskEventRow
from server.tasks.workers.webhook_deliver import NOTICE_TYPE, notice_body
from tests.unit.test_examples_smoke import load, loom_time, serve

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "guides" / "post-task-results.md"
EXAMPLE = ROOT / "examples" / "task_result_receiver.py"
NOW = 1_800_000_000  # `verify` takes the time as an argument: no wall clock here


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return load("task_result_receiver", monkeypatch)


def _section(heading: str) -> str:
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index(f"\n{heading}\n")
    end = text.find("\n## ", start + len(heading) + 2)
    return text[start : end if end != -1 else None]


def _blocks(section: str, lang: str) -> list[str]:
    return re.findall(rf"^```{lang}\n(.*?)^```$", section, re.S | re.M)


def _event(seq: int, task_id: str, event: str, from_status: str, to_status: str) -> TaskEventRow:
    """One event as `notice_body` reads it and as the notice carries it."""
    row = {"seq": seq, "task_id": task_id, "event": event}
    return cast(TaskEventRow, {**row, "from_status": from_status, "to_status": to_status})


def test_the_guide_embeds_the_example() -> None:
    """In parts, each a code block one translation request can hold, joined by the two
    blank lines between top-level definitions."""
    parts = _blocks(_section("## The receiver"), "python")
    assert "\n\n".join(parts) == EXAMPLE.read_text(encoding="utf-8")


def test_the_printed_notice_parses() -> None:
    (printed,) = _blocks(_section("## Have Loom announce finished tasks"), "json")
    notice = json.loads(printed)
    built = json.loads(
        notice_body("acme", "ci-bot", 0, [_event(7, "t-1", "done", "in_progress", "done")])
    )
    assert notice.keys() == built.keys()
    assert all(event.keys() == built["events"][0].keys() for event in notice["events"])
    assert notice["type"] == NOTICE_TYPE and notice["pull"] == "task.pull"
    assert notice["count"] == len(notice["events"])
    assert notice["last_seq"] == notice["events"][-1]["seq"] > notice["since_seq"]


def test_the_register_call_sends_back_every_setting() -> None:
    """A setting the call leaves out is reset to its default, so the guide's KEEP
    names every setting `inbox.list` returns and `inbox.register` takes."""
    (code,) = _blocks(_section("## Have Loom announce finished tasks"), "python")
    keep = set(re.findall(r'"(\w+)"', code[code.index("KEEP = (") : code.index(")")]))
    settings = set(InboxRegisterInput.model_fields) & set(InboxPayload.model_fields)
    assert keep == settings - {"org", "inbox", "webhook_url"}


@pytest.mark.parametrize(
    "raw",
    [
        "whsec_" + base64.b64encode(b"a key of twenty-four b").decode(),
        # A wrapped value: Loom drops the whitespace inside a `whsec_` secret too.
        "whsec_"
        + base64.b64encode(b"a key of twenty-four b").decode()[:12]
        + "\n  "
        + base64.b64encode(b"a key of twenty-four b").decode()[12:],
        "a plain secret",
    ],
)
def test_the_receiver_verifies_what_loom_signs(receiver: ModuleType, raw: str) -> None:
    body = notice_body("acme", "ci-bot", 3, [_event(7, "t-1", "done", "in_progress", "done")])
    headers = signed_headers(
        secret_bytes(raw), msg_id="7", timestamp=NOW, body=body, user_agent="loom-task-webhook/1"
    )
    assert receiver.verify(raw, headers, body, now=NOW)
    assert receiver.verify(raw, headers, body, now=NOW + 300)
    rotated = {**headers, "webhook-signature": "v1,AAAA " + headers["webhook-signature"]}
    assert receiver.verify(raw, rotated, body, now=NOW)

    assert not receiver.verify(raw, headers, body.replace(b"ci-bot", b"ci-bat"), now=NOW)
    assert not receiver.verify("another secret", headers, body, now=NOW)
    assert not receiver.verify(raw, headers, body, now=NOW + 301)
    assert not receiver.verify(raw, headers, body, now=NOW - 301)
    for name in ("webhook-id", "webhook-timestamp", "webhook-signature"):
        missing = {k: v for k, v in headers.items() if k != name}
        assert not receiver.verify(raw, missing, body, now=NOW), name
    unsigned = {**headers, "webhook-signature": headers["webhook-signature"].replace("v1,", "v2,")}
    assert not receiver.verify(raw, unsigned, body, now=NOW)
    # `http.server` reads a header as latin-1: a byte outside ASCII is a refusal too.
    assert not receiver.verify(raw, {**headers, "webhook-signature": "v1,\xe9"}, body, now=NOW)
    # More digits than `int` converts: a refusal, not an error in the handler's thread.
    assert not receiver.verify(raw, {**headers, "webhook-timestamp": "9" * 5_000}, body, now=NOW)


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("https://github.com/acme/api/issues/812", ("github", "acme/api", 812)),
        ("https://github.com/acme/api/pull/815#issuecomment-1", ("github", "acme/api", 815)),
        ("https://github.com/acme/api/issues/812/", ("github", "acme/api", 812)),
        ("https://linear.app/acme/issue/ENG-123/fix-the-flaky-test", ("linear", "ENG-123", 0)),
        ("https://linear.app/acme/issue/ENG-123", ("linear", "ENG-123", 0)),
        ("http://github.com/acme/api/issues/812", None),
        ("https://github.com/acme/api/issues/812abc", None),
        ("https://github.com/acme/api/issues/", None),
        ("https://github.com/acme/issues/812", None),
        # The owner and repository go into the API path: only GitHub's name characters.
        ("https://github.com/acme/.github/issues/3", ("github", "acme/.github", 3)),
        ("https://github.com/acme/my_api.js/issues/3", ("github", "acme/my_api.js", 3)),
        ("https://github.com/acme/a\x01b/issues/1", None),
        ("https://github.com/acme/x?y/issues/1", None),
        ("https://github.com/acme/x#y/issues/1", None),
        ("https://github.com/acme/a%2Fb/issues/1", None),
        ("https://github.com/acme/../issues/1", None),
        ("https://github.com/acme/./issues/1", None),
        ("https://github.com/../api/issues/1", None),
        ("https://example.com/acme/api/issues/812", None),
        ("https://linear.app/acme/issue/eng-123", None),
        ("see https://github.com/acme/api/issues/812", None),
        ("the standup on Monday", None),
        ("", None),
    ],
)
def test_targets(receiver: ModuleType, origin: str, expected: tuple[str, str, int] | None) -> None:
    got = receiver.target(origin)
    assert (got and (got.host, got.ref, got.number)) == expected


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        ("https://github.com/acme/api/issues/812", True),
        ("https://github.com/Acme/API/pull/815", True),
        ("https://github.com/acme/web/issues/1", False),
        ("https://github.com/tools/cli/issues/1", True),
        ("https://github.com/tools-fork/cli/issues/1", False),
        ("https://github.com/other/api/issues/1", False),
        ("https://linear.app/acme/issue/ENG-123", True),
        ("https://linear.app/acme/issue/OPS-7", False),
        ("https://linear.app/acme/issue/ENGX-1", False),
    ],
)
def test_the_allow_list_names_where_the_token_writes(
    receiver: ModuleType, origin: str, allowed: bool
) -> None:
    allow = receiver.Allow(frozenset({"acme/api", "tools/*"}), frozenset({"ENG"}))
    assert (receiver.target(origin) in allow) is allowed
    assert receiver.target(origin) not in receiver.Allow()


@pytest.mark.parametrize(
    ("where", "error"),
    [
        ([], "name where it may comment"),
        (["--repo", "acme"], "--repo takes OWNER/NAME"),
        (["--repo", "https://github.com/acme/api"], "--repo takes OWNER/NAME"),
        # Each tracker it may comment on needs its token before anything is queued.
        (["--repo", "acme/api", "--linear-team", "ENG"], "--linear-team needs LINEAR_API_KEY"),
    ],
)
def test_the_receiver_starts_only_when_told_where_it_may_comment(
    receiver: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    where: list[str],
    error: str,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "<github token>")
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    with pytest.raises(SystemExit) as refused:
        receiver.main(["--poll", "--inbox", "ci-bot", *where])
    assert refused.value.code == 2
    assert error in capsys.readouterr().err


def test_the_receiver_strips_the_line_break_a_secret_file_leaves(
    receiver: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    given: dict[str, str] = {}

    async def run(args: object, secret: str, env: dict[str, str]) -> None:
        given.update(env)

    monkeypatch.setattr(receiver, "_run", run)
    monkeypatch.setenv("GITHUB_TOKEN", "<github token>\r\n")
    monkeypatch.setenv("LINEAR_API_KEY", "\n")
    assert receiver.main(["--poll", "--inbox", "ci-bot", "--repo", "acme/api"]) == 0
    assert given == {"GITHUB_TOKEN": "<github token>", "LINEAR_API_KEY": ""}
    # A token that is only white space is no token.
    monkeypatch.setenv("GITHUB_TOKEN", " \n")
    with pytest.raises(SystemExit) as refused:
        receiver.main(["--poll", "--inbox", "ci-bot", "--repo", "acme/api"])
    assert refused.value.code == 2
    assert "--repo needs GITHUB_TOKEN" in capsys.readouterr().err


def test_a_redelivered_event_is_queued_once(receiver: ModuleType, tmp_path: Path) -> None:
    first = [
        _event(1, "t-1", "claimed", "todo", "in_progress"),
        _event(2, "t-1", "done", "in_progress", "done"),
    ]
    # Loom retried the batch after a failure, and it grew meanwhile under a new webhook-id.
    grown = [
        *first,
        _event(3, "t-2", "wont_do", "todo", "wont_do"),
        _event(4, "t-3", "progress", "in_progress", "in_progress"),
        # Declined in triage: the owner never took it on, and its poster chose its origin.
        _event(5, "t-4", "wont_do", "triage", "wont_do"),
    ]
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        assert store.queue("ci-bot", first) == 1
        assert store.queue("ci-bot", grown) == 1
        assert store.queue("ci-bot", grown) == 0
        # The same seq in another inbox is another event.
        assert store.queue("other", first) == 1
        assert [(r.inbox, r.seq, r.task_id, r.status) for r in store.due()] == [
            ("ci-bot", 2, "t-1", "done"),
            ("other", 2, "t-1", "done"),
            ("ci-bot", 3, "t-2", "wont_do"),
        ]
        store.mark("ci-bot", 2, "posted")
    # A restart reads the same file: a posted event stays posted.
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        assert store.queue("ci-bot", grown) == 0
        assert [(r.inbox, r.seq) for r in store.due()] == [("other", 2), ("ci-bot", 3)]


def test_a_failed_post_waits_longer_each_time_then_stops(
    receiver: ModuleType, tmp_path: Path
) -> None:
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        store.queue("ci-bot", [_event(5, "t-1", "failed", "in_progress", "failed")])
        now = 1_000.0
        waits = []
        for _ in range(receiver.MAX_TRIES - 1):
            assert not store.failed("ci-bot", 5, now=now)
            wait = next(s for s in range(1, 10**6) if store.due(now=now + s))
            waits.append(wait)
            now += wait
        assert waits == [receiver.RETRY_SECONDS * 2**n for n in range(receiver.MAX_TRIES - 1)]
        assert store.failed("ci-bot", 5, now=now)
        assert store.due(now=now + 10**9) == []


def test_the_cursor_and_each_inbox_first_sight_survive_a_restart(
    receiver: ModuleType, tmp_path: Path
) -> None:
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        assert store.cursor("ci-bot") == 0
        store.advance("ci-bot", 42)
        # A first poll records the time; a later read keeps it.
        assert store.first_seen("ci-bot", now=1_000.0) == 1_000.0
        assert store.first_seen("ci-bot", now=1_500.0) == 1_000.0
        # Another inbox on the same file: its first notice, even one with no finished
        # event, dates its history, not the file's first inbox.
        store.queue("ops", [_event(3, "t-1", "claimed", "todo", "in_progress")], now=2_000.0)
        store.queue("ops", [_event(4, "t-1", "done", "in_progress", "done")], now=3_000.0)
        assert store.first_seen("ops", now=4_000.0) == 2_000.0
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        assert (store.cursor("ci-bot"), store.cursor("other")) == (42, 0)
        assert (store.first_seen("ci-bot"), store.first_seen("ops")) == (1_000.0, 2_000.0)


def _task(**fields: Any) -> dict[str, Any]:
    return {"task_id": "t-1", "title": "Fix the flaky upload test", "reason": "", **fields}


def test_the_comment_quotes_the_result_and_never_the_brief(receiver: ModuleType) -> None:
    brief = {"objective": "a brief stays in Loom"}
    done = receiver.comment(_task(outcome={"summary": " Fixed in #815. "}, brief=brief), "done", 9)
    assert (
        done
        == 'Loom task "Fix the flaky upload test" is done.\n\nFixed in #815.\n\nloom-task: t-1 event 9'
    )
    as_json = receiver.comment(_task(outcome={"pr": 815, "summary": 3}, brief=brief), "done", 9)
    assert '{"pr":815,"summary":3}' in as_json
    declined = receiver.comment(_task(outcome={}, reason="a duplicate of 790"), "wont_do", 10)
    assert declined.splitlines()[0] == 'Loom task "Fix the flaky upload test" is won\'t do.'
    assert "Reason: a duplicate of 790" in declined
    long = receiver.comment(_task(outcome={"summary": "x" * 5000}), "failed", 11)
    assert "x" * receiver.TEXT_LIMIT in long and "x" * (receiver.TEXT_LIMIT + 1) not in long
    for text in (done, as_json, declined, long):
        assert "objective" not in text and "a brief" not in text


@pytest.mark.parametrize(
    ("token", "error"),
    [("<github token>\n", "LocalProtocolError"), ("<github tøken>", "UnicodeEncodeError")],
)
async def test_a_failed_post_is_logged_without_the_token(
    receiver: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    token: str,
    error: str,
) -> None:
    """httpx refuses a header outside ASCII, and h11 one with a line break, in an error
    whose text holds the header: the log names the error's type, and the last try."""
    task = _task(
        status="done",
        version=7,
        disclosure="public_ok",
        origin="https://github.com/acme/api/issues/812",
        outcome={"summary": "Fixed."},
        updated_at=loom_time(NOW),
    )
    serve(monkeypatch, lambda op, body: {"found": True, "task": task})

    def h11(request: httpx.Request) -> httpx.Response:
        # What h11 raises for a header with a line break, before a byte is sent.
        value = request.headers["authorization"].encode()
        raise httpx.LocalProtocolError(f"Illegal header value {value!r}")

    caplog.set_level(logging.INFO, logger="task_result_receiver")
    drain = functools.partial(
        receiver.drain,
        allow=receiver.Allow(frozenset({"acme/api"})),
        max_disclosure="public_ok",
        env={"GITHUB_TOKEN": token},
    )
    with closing(receiver.Store(tmp_path / "receiver.sqlite")) as store:
        store.queue("ci-bot", [_event(7, "t-1", "done", "in_progress", "done")], now=NOW)
        async with (
            receiver.Agent("acme", "my-team", "task-result-receiver") as agent,
            httpx.AsyncClient(transport=httpx.MockTransport(h11)) as http,
        ):
            assert await drain(agent, http, store) == 0
            # The tries before the last, each due at once.
            for _ in range(receiver.MAX_TRIES - 2):
                store.failed("ci-bot", 7, now=0.0)
            assert await drain(agent, http, store) == 0
        assert store.due(now=NOW + 10**9) == []
    logged = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == receiver.log.name]
    where = f"task t-1 event 7 not posted to github acme/api#812: {error}"
    assert logged == [
        (logging.WARNING, f"{where}; tried again later"),
        (logging.ERROR, f"{where}; gave up after {receiver.MAX_TRIES} tries"),
    ]
    assert token.strip() not in caplog.text


def test_the_handler_queues_a_verified_notice_and_refuses_the_rest(
    receiver: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "receiver.sqlite"
    wake = threading.Event()
    server = receiver.serve(0, "a plain secret", path, wake.set)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/"
        body = notice_body("acme", "ci-bot", 0, [_event(7, "t-1", "done", "in_progress", "done")])
        # The receiver checks the timestamp against its own clock: sign with that clock.
        signed = signed_headers(
            b"a plain secret", msg_id="7", timestamp=int(time.time()), body=body, user_agent="t"
        )
        with httpx.Client(trust_env=False) as client:
            refused = client.post(url, content=body, headers={**signed, "webhook-id": "8"})
            assert refused.status_code == 401 and not wake.is_set()
            assert client.post(url, content=body, headers=signed).status_code == 204
            assert client.get(url).status_code == 501
        assert wake.is_set()
        # A length that is not a count, or one above the bound, is refused before a read.
        too_long = str(receiver.MAX_NOTICE_BYTES + 1)
        for length, status in (("-1", 411), ("", 411), (too_long, 413), ("9" * 5_000, 413)):
            raw = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            raw.putrequest("POST", "/")
            raw.putheader("Content-Length", length)
            raw.endheaders()
            assert raw.getresponse().status == status, length
            raw.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    with closing(receiver.Store(path)) as store:
        assert [(r.inbox, r.seq) for r in store.due()] == [("ci-bot", 7)]
