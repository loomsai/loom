"""The shared helper of the sign-in header cases: what its refusal check passes and
fails, and what its op handler and its blocking request do."""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator

import httpx
import pytest
from loom.errors import AuthInvalid, BackendUnavailable, LoomError

from tests.unit.sdk_signin_header import NOT_HEADER_TEXT, Op, assert_refusal, blocking_get, no_part

_SOURCE = "the token from login:work"
_TEXT = f"{_SOURCE} {NOT_HEADER_TEXT}"
# A logger no library configures, so its DEBUG records reach the capture.
_OTHER = "made_up.http_library"


def test_the_refusal_check_passes_the_sdk_s_refusal_beside_quiet_records(caplog) -> None:
    """Fails when the check refuses the SDK's auth refusal with the exact text and no
    cause, raised beside records that hold no part of the token and warn of no retry."""
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("loom").error("/v1/memory.set failed after 3 ms: AuthInvalid")
        logging.getLogger(_OTHER).warning("a made-up line of another logger")
    assert_refusal(AuthInvalid(_TEXT), _SOURCE, caplog)


def _another_class() -> LoomError:
    return BackendUnavailable(_TEXT)


def _another_text() -> LoomError:
    return AuthInvalid(f"{_SOURCE} is refused")


def _retryable() -> LoomError:
    err = AuthInvalid(_TEXT)
    err.detail = {"retryable": True}
    return err


def _with_a_cause() -> LoomError:
    err = AuthInvalid(_TEXT)
    err.__cause__ = ValueError("made up")
    return err


def _with_a_context() -> LoomError:
    err = AuthInvalid(_TEXT)
    err.__context__ = ValueError("made up")
    return err


def _printed_with_a_part() -> LoomError:
    err = AuthInvalid(_TEXT)
    err.add_note("sk-made")
    return err


def _beside_a_record_with_a_part() -> LoomError:
    logging.getLogger(_OTHER).debug("a made-up line: %r", "Bearer sk-made\nup-key")
    return AuthInvalid(_TEXT)


def _beside_a_retry_warning() -> LoomError:
    logging.getLogger("loom").warning("/v1/memory.set attempt 1/3; retrying in 0.10 s")
    return AuthInvalid(_TEXT)


@pytest.mark.parametrize(
    "spoiled",
    [
        _another_class,
        _another_text,
        _retryable,
        _with_a_cause,
        _with_a_context,
        _printed_with_a_part,
        _beside_a_record_with_a_part,
        _beside_a_retry_warning,
    ],
    ids=[
        "another class",
        "another text",
        "retryable",
        "a cause",
        "a context",
        "a part in the printed traceback",
        "a part in a log record",
        "a retry warning",
    ],
)
def test_the_refusal_check_fails_what_is_not_the_quiet_refusal(
    caplog, spoiled: Callable[[], LoomError]
) -> None:
    """Fails when the check passes an error of another class or text, a retryable one,
    one with a cause or a context, one whose printed traceback holds a part of the
    token, or one raised beside a record that holds a part or warns of a retry."""
    with caplog.at_level(logging.DEBUG):
        err = spoiled()
    with pytest.raises(AssertionError):
        assert_refusal(err, _SOURCE, caplog)


def test_a_text_with_either_half_of_the_made_up_token_holds_a_part() -> None:
    """Fails when a text that holds one half of the made-up token counts as holding no
    part of it."""
    assert no_part("Bearer t1")
    assert not no_part("b'Bearer sk-made") and not no_part("up-key'")


class _Bearer(httpx.Auth):
    """Writes one made-up token on each request."""

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = "Bearer t1"
        yield request


def test_the_op_handler_answers_each_status_in_turn_then_200_and_keeps_every_header() -> None:
    """Fails when the handler answers its statuses out of turn, does not go on with 200,
    or does not keep the `Authorization` header of each request."""
    op = Op(401, 503)
    with httpx.Client(base_url="https://loom.example", transport=httpx.MockTransport(op)) as c:
        statuses = [
            c.get("/v1/ping", headers={"Authorization": f"Bearer t{n}"}).status_code
            for n in (1, 2, 3)
        ]
        statuses.append(c.get("/v1/ping").status_code)
    assert statuses == [401, 503, 200, 200]
    assert op.bearers == ["Bearer t1", "Bearer t2", "Bearer t3", ""]


def test_the_blocking_request_is_one_request_to_the_base_url_authorized_by_the_auth() -> None:
    """Fails when the blocking request goes elsewhere than the base URL, is sent more
    than once, or does not carry what the auth it is given writes."""
    urls: list[str] = []
    op = Op()

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return op(request)

    blocking_get("https://loom.example", _Bearer(), handler)
    assert urls == ["https://loom.example/v1/ping"]
    assert op.bearers == ["Bearer t1"]
