"""`X-Loom-Unmapped-Person`: a trusted caller acting as itself names the upstream user it
answers, who has no Loom account. The request's receipts and its ledger row then name
`unmapped:<id>`; from any other caller the header changes nothing and the answer names it
in `ignored_args` and `X-Loom-Ignored-Args`.

A defect these fail on: the header honoured from an untrusted caller or one acting for
someone, a value leaking into the next request, a malformed value stored, or an ignored
header the answer does not name.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException

import server.auth.bearer as bearer_mod
from server.auth import unmapped_person
from server.auth.jwt import AuthInfo, Role
from server.core.naming import SENTINEL
from server.transport import _common
from server.transport import http as http_mod

HEADER = unmapped_person.HEADER
TRUSTED = "sa:chat-gateway"


class _Request:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


def _auth(subject: str = TRUSTED) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )


async def _extract(headers: dict[str, str], subject: str = TRUSTED) -> AuthInfo | None:
    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth(subject)),
        patch.object(http_mod.settings, "trusted_callers", TRUSTED),
    ):
        return await http_mod._extract_auth(
            _Request({"Authorization": "Bearer t", **headers})  # type: ignore[arg-type]
        )


async def test_a_trusted_caller_acting_as_itself_names_the_person() -> None:
    out = await _extract({HEADER: "U0ACME42"})
    assert out is not None and out.subject == TRUSTED and not out.impersonated_by
    assert unmapped_person.person() == "unmapped:U0ACME42"
    assert unmapped_person.ignored() == []


@pytest.mark.parametrize(
    ("headers", "subject"),
    [
        ({HEADER: "U0ACME42"}, "sa:other"),  # not a trusted caller
        ({HEADER: "U0ACME42", "X-Loom-On-Behalf-Of": "ana@acme.com"}, TRUSTED),  # acting for
        ({HEADER: "not a valid id!"}, "sa:other"),  # malformed, but not honoured: no refusal
    ],
)
async def test_the_header_from_any_other_caller_is_ignored_and_named(
    headers: dict[str, str], subject: str
) -> None:
    out = await _extract(headers, subject)
    assert out is not None
    assert unmapped_person.person() == ""
    assert unmapped_person.ignored() == [HEADER]


@pytest.mark.parametrize("value", ["has space", "x" * 257, "semi;colon"])
async def test_a_malformed_value_from_a_trusted_caller_is_refused(value: str) -> None:
    with pytest.raises(HTTPException) as caught:
        await _extract({HEADER: value})
    assert caught.value.status_code == 422
    detail: Any = caught.value.detail
    assert detail["code"] == "VALIDATION_FAILED"
    assert detail["reason"] == "unmapped_person_invalid"
    assert unmapped_person.person() == ""


async def test_a_request_without_the_header_never_reads_an_earlier_ones() -> None:
    await _extract({HEADER: "U0ACME42"})
    assert unmapped_person.person() == "unmapped:U0ACME42"
    await _extract({}, "sa:other")
    assert (unmapped_person.person(), unmapped_person.ignored()) == ("", [])


def test_the_shape_takes_member_ids_logins_and_addresses() -> None:
    with patch.object(http_mod.settings, "trusted_callers", TRUSTED):
        for value in ("U0ACME42", "ana.ruiz", "ana@example.com", "team:T01-x_y"):
            unmapped_person.bind(_auth(), f"  {value} ")
            assert unmapped_person.person() == f"unmapped:{value}"


def test_the_answer_names_an_ignored_header_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import arg_check

    monkeypatch.setattr(unmapped_person, "ignored", lambda: [HEADER])
    op = OPERATIONS_BY_NAME["memory.keys"]
    args = {"org": "acme", "namespace": "n", "colour": "blue"}
    result = op.output_model.model_validate({"keys": []})
    body = arg_check.response_body(op, args, result)
    assert body["ignored_args"][0] == HEADER and "colour" in body["ignored_args"]
    header = arg_check.header_value(op, args, result)
    assert header.split(",")[0] == HEADER and "colour" in header.split(",")


def test_an_honoured_header_files_the_ledger_row_under_the_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unmapped_person, "person", lambda: "unmapped:U0ACME42")
    base = {"org": "acme", "namespace": "n", "agent": "a", "session_id": SENTINEL}
    assert _common._with_unmapped_person({**base, "user_id": SENTINEL})["user_id"] == (
        "unmapped:U0ACME42"
    )
    # A user the call names stays; a row under no org takes nobody.
    assert _common._with_unmapped_person({**base, "user_id": "u1"})["user_id"] == "u1"
    nobody = {**base, "org": SENTINEL, "user_id": SENTINEL}
    assert _common._with_unmapped_person(nobody)["user_id"] == SENTINEL
