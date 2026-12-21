"""The secret patterns' copies agree: the server detector, the CLI and Python SDK
redactors and the committed-secret gate each read every case of
`sdk/testdata/secret_vectors.json`, and each database client it names, as it says. The
TypeScript SDK (`sdk/typescript/src/secret-vectors.test.ts`) and the plugin
(`integrations/claude-code-plugin/tests/secret-vectors.test.mjs`) run the same cases.

A case's text is its parts joined, so the fixture holds no credential a scan would find;
the joined texts exist only while a test runs.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest
from loom.pointers import redact_secrets as sdk_redact

from scripts.gates import check_no_secrets as gate
from server.cli._transcript_exports import redact_secrets as cli_redact
from server.memory.domain import sensitivity
from tests.unit.code_fixtures import grows_linearly

ROOT = Path(__file__).resolve().parents[2]
VECTORS: dict[str, Any] = json.loads(
    (ROOT / "sdk/testdata/secret_vectors.json").read_text(encoding="utf-8")
)
CASES: list[dict[str, Any]] = VECTORS["cases"]
# Each client and the flag a test puts its password after.
PASSWORD_CLIENTS: dict[str, str] = VECTORS["password_clients"]
# A password a client's flag carries; joined with it only while a test runs.
_CLIENT_PASSWORD = "Hq4mT8vW2zRk"
HIGH_KINDS = set(get_args(sensitivity.HighKind))
# The kinds of the URL, command-line and link shapes, and the chat token's prefixes.
LINK_AND_COMMAND_KINDS = {
    "chat_token",
    "credentialed_url",
    "password_argument",
    "signed_link",
    "webhook_url",
    "capability_url",
}


REDACTORS: list[Callable[[str], str]] = [cli_redact, sdk_redact]
REDACTOR_IDS = ["cli", "python_sdk"]


def _text(case: dict[str, Any]) -> str:
    return "".join(case["parts"])


def _id(case: dict[str, Any]) -> str:
    return str(case["id"])


def _gate_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> list[Any]:
    (tmp_path / "v.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    return gate._scan("v.txt")


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_the_server_detector_names_each_kind_and_masks_each_secret(case: dict[str, Any]) -> None:
    text = _text(case)
    spans = sensitivity.high_kind_spans(text)
    assert {kind for _, _, kind in spans} == set(case["kinds"])
    assert sensitivity.reads_high(text) == bool(case["kinds"])
    masked = sensitivity.mask_high(text)
    assert not [s for s in case["secret"] if s in masked], masked
    assert [k for k in case["keep"] if k not in masked] == [], masked
    # a masked text, as a client redactor's output, reads as no credential again
    assert not sensitivity.reads_high(masked), masked


@pytest.mark.parametrize("redact", REDACTORS, ids=REDACTOR_IDS)
@pytest.mark.parametrize("case", CASES, ids=_id)
def test_a_client_redactor_removes_each_secret_and_keeps_the_rest(
    redact: Callable[[str], str], case: dict[str, Any]
) -> None:
    out = redact(_text(case))
    assert not [s for s in case["secret"] if s in out], out
    assert [k for k in case["keep"] if k not in out] == [], out
    # the server reads none of these shapes again in what a client sends
    assert not {kind for _, _, kind in sensitivity.high_kind_spans(out)} & LINK_AND_COMMAND_KINDS


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_the_gate_catches_and_passes_as_the_case_says(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _gate_findings(tmp_path, monkeypatch, _text(case))
    assert bool(found) == (case["gate"] == "catch"), [str(f) for f in found]
    # a finding names the place and the rule, never any part of the value
    assert not [f for f in found if f.value[:4] in str(f) or f.value[-4:] in str(f)]
    # the gate reads a file only for the patterns whose text it holds, and drops no finding
    monkeypatch.setattr(gate, "_NEEDLES", dict.fromkeys(gate._NEEDLES, ("",)))
    assert gate._scan("v.txt") == found


@pytest.mark.parametrize(("client", "flag"), PASSWORD_CLIENTS.items())
def test_every_reader_removes_each_database_clients_password(
    client: str, flag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"{client} -h db.internal {flag}{_CLIENT_PASSWORD} app"
    assert "password_argument" in {kind for _, _, kind in sensitivity.high_kind_spans(text)}
    # the mask also takes a flag that reads as an assignment (`--password=`)
    masked = sensitivity.mask_high(text)
    assert _CLIENT_PASSWORD not in masked and masked.startswith(f"{client} -h db.internal ")
    redacted = f"{client} -h db.internal {flag}[redacted] app"
    assert [redact(text) for redact in REDACTORS] == [redacted] * len(REDACTORS)
    assert [f.label for f in _gate_findings(tmp_path, monkeypatch, text)] == [
        "client password argument"
    ]


def test_no_part_of_a_case_is_a_secret_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = [part for case in CASES for part in case["parts"]]
    assert not _gate_findings(tmp_path, monkeypatch, "\n".join(parts))
    caught = [part for case in CASES if case["gate"] == "catch" for part in case["parts"]]
    assert not [part for part in caught if sensitivity.reads_high(part)]


def test_each_link_and_command_kind_has_a_caught_case_and_a_passed_case() -> None:
    caught = {k for case in CASES if case["gate"] == "catch" for k in case["kinds"]}
    passed = {
        case["looks_like"] for case in CASES if case["gate"] == "pass" and "looks_like" in case
    }
    assert LINK_AND_COMMAND_KINDS <= caught
    assert LINK_AND_COMMAND_KINDS <= passed


def test_the_cases_are_well_formed() -> None:
    assert len({case["id"] for case in CASES}) == len(CASES)
    for case in CASES:
        assert case["gate"] in ("catch", "pass"), case["id"]
        assert set(case["kinds"]) <= HIGH_KINDS, case["id"]
        # a case that looks like a kind is a placeholder, a template, a fake word or a
        # mention: the gate passes it, and no consumer must remove anything from it
        if "looks_like" in case:
            assert case["gate"] == "pass" and not case["secret"], case["id"]


# Runs that each URL, link and command-line shape starts on and never completes.
_LONG_RUNS: dict[str, Callable[[int], str]] = {
    "url": lambda n: "a://a:" * (n // 6),
    "url_without_user": lambda n: "a://:" * (n // 5),
    "client": lambda n: "mysql -p " * (n // 9),
    "cache_cli": lambda n: "redis-cli -a" + " " * n,
    "env": lambda n: "A_" * (n // 2) + "PASSWORD",
    "env_values": lambda n: "=A_PASSWORD" * (n // 11),
    "signed_link": lambda n: "&sig=a1" * (n // 7),
    "capability": lambda n: "?key=" + "a-" * (n // 2),
    "webhook": lambda n: "https://x.example/webhooks/" + "a1/" * (n // 3),
    "webhook_host": lambda n: "https://hooks.x/" * (n // 16),
}


@pytest.mark.parametrize("redact", REDACTORS, ids=REDACTOR_IDS)
@pytest.mark.parametrize("shape", sorted(_LONG_RUNS))
def test_a_client_redactor_reads_each_long_run_in_linear_time(
    redact: Callable[[str], str], shape: str
) -> None:
    make = _LONG_RUNS[shape]
    grows_linearly(lambda n: redact(make(n)), 20_000, 80_000)


def test_the_gate_and_the_cases_name_the_detectors_database_clients() -> None:
    assert gate.PASSWORD_CLIENTS == sensitivity.PASSWORD_CLIENTS == tuple(PASSWORD_CLIENTS)
