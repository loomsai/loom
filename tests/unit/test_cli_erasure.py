"""`loom erasure speaker preview` (the Python SDK's command): what it sends, the lines it
prints in their order, the file `--save` writes and `--from-preview` reads back, and a
refusal's exit."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_erasure

from server.cli.login import SDK_COMMANDS
from tests.unit.test_cli_curator import _wired

HASH = "5cf46cd89515601e0d2a3cc601e9b853074d1908a938141a9ba650a02614079a"


def _doc(uri: str, **kw: Any) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "title": "Weekly planning",
        "item_time": "2026-10-02T15:00:00",
        "item_type": "meeting_transcript",
        "source_name": "Weekly",
        "revision": 1,
        "matched_names": ["Ana Ruiz"],
        "selected_names": ["Ana Ruiz"],
        "match_basis": "email",
        "turns": 3,
        "turn_sha256s": ["a" * 64],
        "participant_only": False,
        "on_hold": False,
        "hold_ids": [],
        "deleted": False,
        "deleted_at": None,
        **kw,
    }


def _block(**kw: Any) -> dict[str, Any]:
    return {
        "namespace": "eng",
        "documents": [],
        "documents_more": 0,
        "unchecked": [],
        "resolved": [],
        "name_suggestions": [],
        "titles_naming": [],
        "held": [],
        "decisions_quoting": [],
        "decisions_naming": [],
        "decisions_outside_scope": 0,
        "mentions": 0,
        "changes": [],
        **kw,
    }


def _answer(*blocks: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {
        "namespaces": list(blocks),
        "preview_sha256": HASH,
        "leads_with_unchecked": False,
        "as_of": "2026-12-01T00:00:00",
        "truncated": False,
        "unchecked_namespaces": [],
        **kw,
    }


DOCS = [
    _doc("zoom://1/rest"),
    _doc("zoom://1/held", on_hold=True, hold_ids=["H-7"], item_time="2026-11-04T00:00:00"),
    _doc("zoom://1/gone", deleted=True, deleted_at="2026-12-03T10:00:00"),
    _doc(
        "zoom://1/name",
        match_basis="name_only",
        matched_names=["Ana R."],
        selected_names=["Ana R."],
    ),
    _doc(
        "zoom://1/name-held",
        match_basis="name_only",
        matched_names=["Ana R."],
        selected_names=[],
        on_hold=True,
        hold_ids=["H-7"],
        item_time="2026-09-25T00:00:00",
    ),
]
FULL = _block(
    documents=DOCS,
    unchecked=[
        {
            "source_name": "Weekly",
            "documents": 412,
            "reason": "no_participant_emails",
            "hint": "Weekly (Zoom): 412 transcripts have no attendee emails",
        }
    ],
    resolved=[{"email": "ana@acme.com", "workspace": "acme", "member_ids": ["U0123\x1b[2J"]}],
    name_suggestions=[
        {"label": "Ana R.", "sources": [{"name": "Weekly", "items": 37}], "sample_turn": "hi"}
    ],
    titles_naming=[
        {
            "source_uri": "zoom://1/rest",
            "title": "Interview: Ana Ruiz\x1b[2J",
            "matched_text": "Ana Ruiz",
            "can_retitle": True,
            "decisions_citing": 2,
        },
        {
            "source_uri": "slack://T1/C1",
            "title": "ana-ruiz-onboarding",
            "matched_text": "ana-ruiz",
            "can_retitle": False,
            "decisions_citing": 0,
        },
    ],
    held=[
        {"source_uri": "zoom://1/held", "hold_ids": ["H-7"]},
        {"source_uri": "zoom://1/name-held", "hold_ids": ["H-7"]},
    ],
    decisions_quoting=[
        {
            "memory_id": f"m{i}",
            "namespace": "eng",
            "memory_key": f"k{i}",
            "outcome": "",
            "frozen": i < 2,
            "frozen_by": "pinned" if i < 2 else "",
            "source_uri": "",
        }
        for i in range(9)
    ],
    decisions_naming=[{"memory_id": f"n{i}", "namespace": "eng", "outcome": ""} for i in range(3)],
    decisions_outside_scope=2,
    mentions=27,
    documents_more=12,
    changes=["1 thread has new replies, none by this person"],
)


class _Wire:
    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        status, body = self.replies.pop(0)
        return httpx.Response(status, json=body)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: tuple[int, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["erasure", "speaker", "preview", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_erasure_is_listed_among_the_sdk_commands() -> None:
    assert "erasure" in SDK_COMMANDS
    assert ("erasure", cli_erasure) in cli.FAMILIES


def test_the_preview_sends_the_namespaces_and_identifiers(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired((200, _answer(_block())))
    code, _, err = _run(
        capsys,
        "--namespace",
        "eng",
        "--email",
        "ana@acme.com",
        "--speaker-name",
        "Ana R.",
        "--org",
        "acme",
    )
    assert (code, err) == (0, "")
    [(op, body)] = wire.calls
    assert op == "erasure.speaker_preview"
    assert body["namespaces"] == ["eng"]
    assert body["identifiers"] == {
        "emails": ["ana@acme.com"],
        "slack_user_ids": [],
        "speaker_names": ["Ana R."],
    }
    assert body["org"] == "acme"


def test_the_lines_put_what_could_not_be_checked_first_and_documents_after_the_summary(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, _answer(FULL, unchecked_namespaces=["sales", "support"])))
    code, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    lines = out.splitlines()
    assert code == 0
    assert lines[0].startswith(
        "Not checked: 2 namespaces (sales, support). Preview them with --namespace"
    )
    assert lines[1] == "Not checked: Weekly (Zoom): 412 transcripts have no attendee emails"
    assert lines[2] == "Resolved: ana@acme.com -> U0123\\x1b[2J (acme)"
    assert lines[3] == 'Names this person may appear under: "Ana R." (37 documents of Weekly)'
    summary = lines[4]
    assert summary.startswith("eng: 5 documents (3 by email, 2 by name only), ")
    assert "9 decisions quote the person (2 kept by a person)" in summary
    assert "3 decisions name the person without quoting them" in summary
    assert "27 mentions by other speakers stay (never erased)" in summary
    assert "2 on legal hold (H-7)" in summary
    assert lines[5] == "eng: 1 deleted transcript still restorable (erasing removes them for good)"
    assert lines[6].startswith(
        "eng: 12 more documents match than Loom lists (1,000 per namespace)."
    )
    assert lines[7] == (
        "2 decisions that quote or name this person are in namespaces you don't administer: "
        "only an org admin's erasure can change them."
    )
    assert "--skip-document NS/ADDRESS" in lines[8]
    # A document line ends with its NS/ADDRESS; a title line starts with it.
    docs = [line for line in lines if line.rsplit("  ", 1)[-1].startswith("eng/zoom://")]
    assert [d.rsplit("  ", 1)[1] for d in docs] == [
        "eng/zoom://1/name",
        "eng/zoom://1/name-held",
        "eng/zoom://1/gone",
        "eng/zoom://1/held",
        "eng/zoom://1/rest",
    ]
    assert docs[1].split("  ")[1:4] == ["name only", "on legal hold H-7", "skipped"]
    assert docs[2].split("  ")[1:3] == ["email", "deleted 2026-12-03, still restorable"]


def test_title_lines_say_what_an_erasure_would_do_and_escape_the_title(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, _answer(FULL)))
    _, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    assert "\x1b" not in out
    titles = [
        line for line in out.splitlines() if "Ana Ruiz\\x1b[2J" in line or "onboarding" in line
    ]
    assert titles == [
        '  eng/zoom://1/rest  "Interview: Ana Ruiz\\x1b[2J"  would be retitled · 2 other decisions cite it',
        '  eng/slack://T1/C1  "ana-ruiz-onboarding"  kept: Slack owns the channel name',
    ]
    assert "Changes since the earlier preview: 1 thread has new replies, none by this person" in out


def test_one_more_document_reads_in_the_singular(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(
        (200, _answer(_block(documents=DOCS, documents_more=1))),
        (200, _answer(_block(documents=DOCS, documents_more=4005))),
    )
    _, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    assert "eng: 1 more document matches than Loom lists (1,000 per namespace)." in out
    _, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    assert "eng: 4,005 more documents match than Loom lists (1,000 per namespace)." in out


def test_limit_cuts_the_document_lines(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired((200, _answer(_block(documents=DOCS))))
    _, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com", "--limit", "2")
    lines = out.splitlines()
    at = lines.index("  3 more documents; see --json")
    assert all("eng/zoom://" in line for line in lines[at - 2 : at])


def test_no_match_says_what_could_not_be_checked(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    unchecked = FULL["unchecked"]
    wired((200, _answer(_block(unchecked=unchecked), leads_with_unchecked=True)))
    _, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    assert out.splitlines() == [
        "Not checked: Weekly (Zoom): 412 transcripts have no attendee emails",
        "No match by these identifiers in the documents Loom could check. 412 documents could "
        "not be checked (above).",
    ]


def test_save_writes_a_private_file_and_prints_the_whole_hash(
    wired: Any, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved = tmp_path / "ana.json"
    wired((200, _answer(FULL, unchecked_namespaces=["sales"])))
    code, out, _ = _run(
        capsys,
        "--namespace",
        "eng",
        "--namespace",
        "sales",
        "--email",
        "ana@acme.com",
        "--save",
        str(saved),
    )
    assert code == 0
    assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600
    data = json.loads(saved.read_text())
    assert (data["v"], data["server"]) == (1, "http://example.invalid")
    assert data["request"]["namespaces"] == ["eng"]
    # Only the document left out: one the selection does not name erases every name.
    assert data["request"]["selection"] == {"eng": {"zoom://1/name-held": []}}
    assert data["answer"]["preview_sha256"] == HASH
    lines = out.splitlines()
    assert f"(sha256 {HASH})" in lines[-2]
    assert lines[-1] == (
        f"Add a suggested name with: loom erasure speaker preview --from-preview {saved} "
        f"--speaker-name 'Ana R.' --save {saved}"
    )


def test_saving_over_a_readable_file_makes_it_private(
    wired: Any, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved = tmp_path / "ana.json"
    saved.write_text("{}")
    saved.chmod(0o644)
    wired((200, _answer(FULL)))
    _run(capsys, "--namespace", "eng", "--email", "ana@acme.com", "--save", str(saved))
    assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600
    assert json.loads(saved.read_text())["v"] == 1


def test_from_preview_merges_the_saved_request_and_skip_document_deselects(
    wired: Any, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved = tmp_path / "ana.json"
    wire = wired((200, _answer(FULL)), (200, _answer(FULL)))
    _run(capsys, "--namespace", "eng", "--email", "ana@acme.com", "--save", str(saved))
    printed_token = "eng/zoom://1/rest"
    code, _, err = _run(
        capsys,
        "--from-preview",
        str(saved),
        "--speaker-name",
        "Ana R.",
        "--skip-document",
        printed_token,
    )
    assert (code, err) == (0, "")
    body = wire.calls[1][1]
    assert body["namespaces"] == ["eng"]
    assert body["identifiers"]["emails"] == ["ana@acme.com"]
    assert body["identifiers"]["speaker_names"] == ["Ana R."]
    # A document the earlier answer selected whole is not named, so the name added now
    # is selected wherever it matches; the skipped ones stay out.
    assert body["selection"] == {"eng": {"zoom://1/rest": [], "zoom://1/name-held": []}}
    assert body["earlier"]["eng"]["zoom://1/rest"] == ["a" * 64]
    assert body["earlier_revisions"]["eng"]["zoom://1/rest"] == 1


def test_a_refusal_exits_1_with_the_servers_words(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {
        "detail": {
            "code": "AUTH_INSUFFICIENT",
            "message": "Previewing an erasure needs admin on eng.",
        }
    }
    wired((403, refusal))
    code, out, err = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com")
    assert (code, out) == (1, "")
    assert (
        err.strip() == "loom erasure: AUTH_INSUFFICIENT: Previewing an erasure needs admin on eng."
    )


def test_json_prints_the_answer_and_no_lines(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired((200, _answer(FULL)))
    code, out, _ = _run(capsys, "--namespace", "eng", "--email", "ana@acme.com", "--json")
    assert code == 0
    assert json.loads(out)["preview_sha256"] == HASH


def test_a_preview_names_the_person_and_where_to_look(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(capsys, "--email", "ana@acme.com")[0] == 2
    assert _run(capsys, "--namespace", "eng")[0] == 2
    assert _run(capsys, "--namespace", "eng", "--email", "a@b.c", "--skip-document", "nope")[0] == 2
