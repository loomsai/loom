"""`loom import` counts a failed write against its one concept, link or batch
and carries on, so the client raises RuntimeError for every failure: no
answer, a non-200 (named by the error envelope, never the raw body, which
quotes the concept back) and a body that is not JSON."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import _client as cli_client
from server.cli import okf
from tests.unit.cli_notes import DEGRADED_NOTE, IGNORED_NOTE, NOTED, in_calls
from tests.unit.login_session import empty_home, refreshes, sign_in
from tests.unit.sdk_signin_header import NOT_HEADER_TEXT, no_part


def _client(handler: Any) -> okf._Client:
    c = okf._Client(argparse.Namespace(server_url="http://loom"), "tok")
    c._c = httpx.AsyncClient(base_url="http://loom", transport=httpx.MockTransport(handler))
    return c


@pytest.mark.parametrize(
    ("handler", "want"),
    [
        (
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=req)),
            "memory.set → no answer (ReadTimeout",
        ),
        (
            lambda req: httpx.Response(
                422,
                json={"detail": [{"msg": "Field required", "input": {"value": "SECRET"}}]},
            ),
            "memory.set → HTTP 422 validation_error: Field required",
        ),
        (lambda req: httpx.Response(200, text="<html>login</html>"), "not a JSON answer"),
    ],
)
async def test_every_failed_post_is_a_runtime_error_without_the_body(
    handler: Any, want: str
) -> None:
    c = _client(handler)
    try:
        with pytest.raises(RuntimeError) as ei:
            await c.post("memory.set", {"value": "SECRET"})
    finally:
        await c.close()
    assert want in str(ei.value)
    assert "SECRET" not in str(ei.value)


async def test_a_json_object_comes_back() -> None:
    c = _client(lambda req: httpx.Response(200, json={"status": "ok"}))
    try:
        assert await c.post("memory.set", {}) == {"status": "ok"}
    finally:
        await c.close()


def _refused(code: str, **detail: Any) -> httpx.Response:
    return httpx.Response(
        429, json={"detail": {"code": code, "message": "retry shortly", **detail}}
    )


async def test_a_call_the_request_pool_refused_is_sent_once_more_after_its_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an evidence batch the server's request pool refused before it ran (a
    429 `SERVER_BUSY` that names its `criticality`, which `memory.import_evidence` meets
    once the pool holds the batch share) is counted failed without one resend after the
    wait the refusal names, when a second refusal is sent a third time, or when a 429
    that names no `criticality` (a rate limit) is sent again."""
    shed = _refused("SERVER_BUSY", reason="requests", criticality="batch", retry_after_s=3)
    answers = iter(
        [
            shed,
            httpx.Response(200, json={"chunks_written": 1}),
            shed,
            shed,
            _refused("RATE_LIMITED", retry_after_s=3),
        ]
    )
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    c = _client(lambda req: next(answers))
    try:
        assert await c.post("memory.import_evidence", {}) == {"chunks_written": 1}
        assert slept == [3.0]
        with pytest.raises(RuntimeError, match="HTTP 429 SERVER_BUSY"):
            await c.post("memory.import_evidence", {})
        assert slept == [3.0, 3.0]
        with pytest.raises(RuntimeError, match="HTTP 429 RATE_LIMITED"):
            await c.post("memory.import_evidence", {})
    finally:
        await c.close()
    assert slept == [3.0, 3.0] and next(answers, None) is None


async def test_a_200_answer_is_counted_into_the_run_and_a_refusal_is_not(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the client of `loom export` and `loom import` does not count the notes of
    an answered call into the open run, or counts a refusal's body: two 200 answers and
    one 422 that carry the same keys are two calls."""
    answers = iter(
        [
            httpx.Response(200, json={"status": "ok", **NOTED}),
            httpx.Response(422, json={"detail": {"code": "VALIDATION_FAILED"}, **NOTED}),
            httpx.Response(200, json=NOTED),
        ]
    )
    c = _client(lambda req: next(answers))
    try:
        with cli_client.run_notes():
            assert await c.post("memory.set", {}) == {"status": "ok", **NOTED}
            with pytest.raises(RuntimeError):
                await c.post("memory.set", {})
            assert await c.post("memory.list", {}) == NOTED
    finally:
        await c.close()
    assert capsys.readouterr().err == in_calls(DEGRADED_NOTE, 2) + in_calls(IGNORED_NOTE, 2)


async def test_a_suite_refusal_is_counted_and_names_the_hash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a concept a required regression suite refused is printed without its
    whole hash (the capped error line cuts it after a long key), is not counted apart
    from other failures, or stops the import of the concepts after it."""
    import argparse
    import json

    from server.core.errors import ChecksRequiredError
    from server.memory.domain import okf_bundle
    from server.memory.domain.suite_gate import Held

    key, sha = "deploy_" + "window_" * 30, "c" * 64
    held = Held(key, "deploys", 3, "missing", 0, 0, 0, sha, False, ("o", "n", "a", "-", "-", key))
    refusal = ChecksRequiredError([held]).mark_value_carried()

    def _handler(req: httpx.Request) -> httpx.Response:
        if json.loads(req.content)["memory_key"] == key:
            return httpx.Response(409, json={"detail": refusal.to_detail()})
        return httpx.Response(200, json={"conflict_verdict": "clear"})

    def _planned(memory_key: str, path: str) -> tuple[okf_bundle.Concept, dict[str, Any]]:
        concept = okf_bundle.Concept(id=path, type="note", title=path, description="")
        payload = {"memory_key": memory_key, "memory_type": "semantic"}
        payload |= {"agent": "okf-sync", "user_id": "-", "session_id": "-"}
        return concept, {**payload, "tags": []}

    args = argparse.Namespace(dry_run=False, verify=False, namespace="n", org="o", no_links=True)
    args.prune = False
    c = _client(_handler)
    try:
        n = await okf._import_concepts(
            c, "o", args, [_planned(key, "ops/deploys"), _planned("coffee", "me/coffee")], {}, []
        )
    finally:
        await c.close()

    assert (n["failed"], n["checks_required"], n["written"]) == (1, 1, 1)
    line = capsys.readouterr().err
    assert "ops/deploys.md: held by required regression suite 'deploys' (revision 3)" in line
    assert f"content hash {sha} " in line
    # The capped line alone would not have carried it.
    assert sha not in str(refusal.message)[:200]
    okf._print_import_summary(n, args, 2, 0, 0, prune_skipped=False, waiting=[])
    assert "1 failed (1 refused by a required suite)" in capsys.readouterr().out


async def test_a_write_over_an_accepted_fact_is_counted_apart(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a concept refused because its key holds an accepted fact is printed
    without its path, code or message, is not counted among the failures and apart
    from them, stops the import of the concepts after it, or when the summary does
    not name it beside a suite refusal."""
    import json

    from server.core.errors import ChecksRequiredError
    from server.memory.domain import okf_bundle
    from server.memory.domain.suite_gate import Held

    message = "The key holds an accepted fact: propose a change to it instead."
    over_fact = {"detail": {"code": "KEY_HOLDS_FACT", "message": message, "echo": "SECRET"}}
    held = Held("held", "deploys", 3, "missing", 0, 0, 0, "c" * 64, False, ("o", "n", "a"))
    by_suite = {"detail": ChecksRequiredError([held]).mark_value_carried().to_detail()}
    refusals = {"fact": over_fact, "held": by_suite}

    def _handler(req: httpx.Request) -> httpx.Response:
        refusal = refusals.get(json.loads(req.content)["memory_key"])
        if refusal:
            return httpx.Response(409, json=refusal)
        return httpx.Response(200, json={"conflict_verdict": "clear"})

    def _planned(memory_key: str) -> tuple[okf_bundle.Concept, dict[str, Any]]:
        concept = okf_bundle.Concept(id=f"ops/{memory_key}", type="note", title="", description="")
        payload = {"memory_key": memory_key, "memory_type": "semantic"}
        payload |= {"agent": "okf-sync", "user_id": "-", "session_id": "-"}
        return concept, {**payload, "tags": [], "value": "SECRET"}

    async def _imported(*keys: str) -> Any:
        c = _client(_handler)
        try:
            return await okf._import_concepts(c, "o", args, [_planned(k) for k in keys], {}, [])
        finally:
            await c.close()

    args = argparse.Namespace(dry_run=False, verify=False, namespace="n", org="o", no_links=True)
    args.prune = False
    n = await _imported("fact", "coffee")
    assert (n["failed"], n["over_fact"], n["written"]) == (1, 1, 1)
    err = capsys.readouterr().err
    assert err == f"  ✗ ops/fact.md: memory.set → HTTP 409 KEY_HOLDS_FACT: {message}\n"
    okf._print_import_summary(n, args, 2, 0, 0, prune_skipped=False, waiting=[])
    assert ", 1 failed (1 over an accepted fact) (" in capsys.readouterr().out

    n = await _imported("held", "fact", "coffee")
    assert (n["failed"], n["checks_required"], n["over_fact"], n["written"]) == (2, 1, 1, 1)
    okf._print_import_summary(n, args, 3, 0, 0, prune_skipped=False, waiting=[])
    out = capsys.readouterr().out
    assert ", 2 failed (1 refused by a required suite, 1 over an accepted fact) (" in out


def _signed_in_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepts: set[str]
) -> tuple[okf._Client, list[str]]:
    """A client signed by a `loom login` session whose stored token is T1, against a
    server that answers 200 to a bearer in `accepts` and 401 to any other."""
    sign_in(empty_home(monkeypatch, tmp_path), default=("http://loom", "T1"))
    args = argparse.Namespace()
    token = okf._resolve_token(args)
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("Authorization", ""))
        if seen[-1].removeprefix("Bearer ") in accepts:
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(401, json={"detail": {"code": "AUTH_INVALID", "message": "expired"}})

    c = okf._Client(args, token)
    c._c = httpx.AsyncClient(
        base_url=args.server_url,
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {token}"},
    )
    return c, seen


async def test_a_sessions_401_is_refreshed_and_resent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an import signed by a `loom login` session counts every write after
    the access token expired as refused."""
    c, seen = _signed_in_client(tmp_path, monkeypatch, {"T2"})
    asked = refreshes(monkeypatch)
    try:
        assert await c.post("memory.set", {}) == {"status": "ok"}
        assert await c.post("memory.set", {}) == {"status": "ok"}
    finally:
        await c.close()
    assert seen == ["Bearer T1", "Bearer T2", "Bearer T2"] and len(asked) == 1


async def test_a_second_401_is_the_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, seen = _signed_in_client(tmp_path, monkeypatch, set())
    asked = refreshes(monkeypatch)
    try:
        with pytest.raises(okf._OpRefused) as ei:
            await c.post("memory.set", {})
    finally:
        await c.close()
    assert ei.value.code == "AUTH_INVALID" and "HTTP 401" in str(ei.value)
    assert seen == ["Bearer T1", "Bearer T2"] and len(asked) == 1


async def test_a_refreshed_token_a_header_cannot_carry_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refreshed token that holds a character outside printable ASCII goes
    on a request of this client, when the 401 does not stand, when the SDK's reason is
    not printed once, or when the error or a line holds a part of the token."""
    c, seen = _signed_in_client(tmp_path, monkeypatch, {"T2"})
    refreshed = "sk-made\nup-key"
    asked = refreshes(monkeypatch, refreshed)
    try:
        with pytest.raises(okf._OpRefused) as ei:
            await c.post("memory.set", {})
    finally:
        await c.close()
    assert ei.value.code == "AUTH_INVALID" and "HTTP 401" in str(ei.value)
    assert seen == ["Bearer T1"] and len(asked) == 1
    out = capsys.readouterr()
    assert out.err == f"the token from login:default {NOT_HEADER_TEXT}\n" and out.out == ""
    assert no_part(out.err + str(ei.value))


async def test_without_a_token_calls_go_unsigned_and_a_401_says_to_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run with no token stops before its first call (a server without
    sign-in, such as Loom Lite, answers it), sends an Authorization header, or ends a
    401 without the `loom login` that signs in."""
    empty_home(monkeypatch, tmp_path)
    args = argparse.Namespace(org=None)
    token = okf._resolve_token(args)
    assert (token, okf._resolve_org(args, token)) == ("", "")
    seen: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("Authorization"))
        return httpx.Response(401, json={"detail": {"code": "AUTH_REQUIRED", "message": "no"}})

    c = okf._Client(args, token)
    c._c = httpx.AsyncClient(
        base_url=args.server_url, transport=httpx.MockTransport(handler), headers=c._c.headers
    )
    try:
        with pytest.raises(okf._OpRefused) as ei:
            await c.post("memory.list", {})
    finally:
        await c.close()
    assert seen == [None]
    assert str(ei.value).endswith("; not signed in; run `loom login`")
