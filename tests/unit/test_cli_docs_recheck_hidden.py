"""`loom docs recheck-hidden`: the count it prints without --apply, the jobs it queues and
polls with --apply, the progress file --resume continues, and a server too old for it.

A defect these fail on: a dry run that queues a job, a document without an original
queued, an outcome counted under another, a document deleted since it was listed ending
the run, a resumed run that queues a finished document again, a count the server could
not read printed as zero, a server that ignores the recheck read as a success or this
build's refusal read as an older server's, or a --json line on standard output that is not
JSON."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli_docs_hidden

from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.docs_cli import ScriptedServer, Wire, docs, wiring

INSPECT = {"hidden_text": {"not_checked": 3, "not_checked_no_original": 1}}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    monkeypatch.setattr(cli_docs_hidden, "PROGRESS_DIR", tmp_path / "recheck-hidden")
    monkeypatch.setattr(cli_docs_hidden, "_POLL_S", 0)
    return wiring(monkeypatch, tmp_path)


def _listed(*uris: str) -> dict[str, Any]:
    return {"rows": [{"source_uri": u, "has_blob": True} for u in uris], "next_cursor": None}


def _queued(n: int) -> dict[str, Any]:
    return {"ingestion_id": f"job-{n}", "state": "pending"}


def test_a_dry_run_counts_and_queues_nothing(capsys: Any, wired: Wire) -> None:
    server = wired(ScriptedServer(knowledge_inspect=[INSPECT]))

    code, out, _ = docs(capsys, "recheck-hidden", "--namespace", "docs")

    assert code == 0
    assert "docs: 3 not checked (2 with a stored original, 1 without)" in out
    assert "reported as text_changed and left as it is" in out
    [sent] = server.sent("knowledge.inspect")
    assert (sent["namespace"], sent["sample_limit"]) == ("docs", 0)
    assert server.sent("knowledge.ingest") == []


def test_a_count_the_server_could_not_read_is_no_zero(capsys: Any, wired: Wire) -> None:
    unread = {"hidden_text": {"not_checked": None, "not_checked_no_original": None}}
    wired(ScriptedServer(knowledge_inspect=[unread]))

    code, out, _ = docs(capsys, "recheck-hidden", "--namespace", "docs")

    assert code == 1
    assert "docs: the server could not count the documents not checked" in out
    assert "0 not checked" not in out


def test_apply_queues_each_document_and_counts_each_outcome(
    capsys: Any, wired: Wire, tmp_path: Path
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_list=[_listed("a.docx", "b.pdf", "c.html", "d.docx", "e.pdf")],
            knowledge_ingest=[
                _queued(1),
                _queued(2),
                (409, {"detail": {"reason": "no_original", "message": "no original"}}),
                _queued(4),
                (404, {"detail": {"message": "no live document at this source_uri"}}),
            ],
            knowledge_ingest_status=[
                {"state": "ready"},
                {"state": "failed", "error_code": "text_changed"},
                {"state": "failed", "error_code": "internal"},
            ],
            knowledge_inspect=[INSPECT],
        )
    )

    code, out, _ = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply")

    assert code == 1  # a job failed
    assert (
        "5 documents: 1 checked, 1 text_changed, 1 no_original, 1 gone, 0 conflict, 1 failed" in out
    )
    assert "still not checked: 3 (1 without a stored original, 1 whose text changed" in out
    assert [b["source_uri"] for b in server.sent("knowledge.ingest")] == [
        "a.docx",
        "b.pdf",
        "c.html",
        "d.docx",
        "e.pdf",
    ]
    assert all(b["recheck_hidden"] is True for b in server.sent("knowledge.ingest"))
    assert server.sent("knowledge.list")[0]["hidden_not_checked"] is True
    saved = json.loads((tmp_path / "recheck-hidden" / "acme.json").read_text())
    assert {e["source_uri"]: e["outcome"] for e in saved} == {
        "a.docx": "checked",
        "b.pdf": "text_changed",
        "c.html": "no_original",
        "d.docx": "failed",
        "e.pdf": "gone",
    }
    assert (tmp_path / "recheck-hidden" / "acme.json").stat().st_mode & 0o777 == 0o600


def test_resume_polls_the_open_jobs_and_skips_the_finished_documents(
    capsys: Any, wired: Wire, tmp_path: Path
) -> None:
    saved = tmp_path / "recheck-hidden" / "acme.json"
    saved.parent.mkdir()
    saved.write_text(
        json.dumps(
            [
                {
                    "namespace": "docs",
                    "source_uri": "a.docx",
                    "ingestion_id": "j",
                    "outcome": "checked",
                },
                {
                    "namespace": "docs",
                    "source_uri": "b.pdf",
                    "ingestion_id": "job-2",
                    "outcome": "queued",
                },
            ]
        )
    )
    server = wired(
        ScriptedServer(
            knowledge_list=[_listed("b.pdf", "c.html")],
            knowledge_ingest=[_queued(3)],
            knowledge_ingest_status=[{"state": "ready"}, {"state": "ready"}],
            knowledge_inspect=[INSPECT],
        )
    )

    code, _, _ = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply", "--resume")

    assert code == 0
    assert [b["source_uri"] for b in server.sent("knowledge.ingest")] == ["c.html"]
    assert [b["ingestion_id"] for b in server.sent("knowledge.ingest_status")] == ["job-2", "job-3"]


def test_json_prints_one_object_per_namespace_and_nothing_else(
    capsys: Any, wired: Wire, tmp_path: Path
) -> None:
    (tmp_path / "recheck-hidden").mkdir()
    (tmp_path / "recheck-hidden" / "acme.json").write_text("[]")  # said replaced
    wired(
        ScriptedServer(
            knowledge_inspect=[INSPECT, INSPECT, INSPECT],
            knowledge_list=[_listed("a.docx")],
            knowledge_ingest=[_queued(1)],
            knowledge_ingest_status=[{"state": "ready"}],
        )
    )

    code, out, err = docs(capsys, "recheck-hidden", "--namespace", "docs", "--json")
    assert code == 0
    assert [json.loads(row) for row in out.splitlines()] == [
        {"namespace": "docs", "not_checked": 3, "not_checked_no_original": 1}
    ]
    assert "reported as text_changed" in err

    code, out, err = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply", "--json")
    assert code == 0
    [outcomes] = [json.loads(row) for row in out.splitlines()]
    assert (outcomes["namespace"], outcomes["checked"], outcomes["failed"]) == ("docs", 1, 0)
    assert "progress file is replaced" in err and "still not checked: 3" in err


@pytest.mark.parametrize(
    "refusal",
    [
        (
            422,
            {
                "detail": {
                    "code": "VALIDATION_FAILED",
                    "message": "Input validation failed",
                    "errors": [{"type": "missing", "loc": ["upload_id"], "msg": "Field required"}],
                }
            },
        ),
        (503, {"detail": {"reason": "rollout_incomplete", "message": "rollout"}}),
        {"ingestion_id": "j", "state": "pending", "ignored_args": ["recheck_hidden"]},
    ],
)
def test_a_server_that_does_not_take_the_recheck_ends_the_run(
    capsys: Any, wired: Wire, refusal: Any
) -> None:
    wired(ScriptedServer(knowledge_list=[_listed("a.docx")], knowledge_ingest=[refusal]))

    code, _, _ = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply")

    assert code == 2


def test_this_builds_refusal_naming_upload_id_fails_the_document_alone(
    capsys: Any, wired: Wire
) -> None:
    refused = {"detail": {"reason": "upload_or_recheck", "message": "Send upload_id to ingest"}}
    wired(
        ScriptedServer(
            knowledge_list=[_listed("a.docx")],
            knowledge_ingest=[(422, refused)],
            knowledge_inspect=[INSPECT],
        )
    )

    code, out, _ = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply")

    assert code == 1 and "1 documents: 0 checked" in out and "1 failed" in out


def test_the_notes_of_every_count_are_printed_once_at_the_end(capsys: Any, wired: Wire) -> None:
    """The counts of two namespaces whose answers name the same part: each line once, at
    the end of the run, in text and under `--json`, whose object for a namespace the
    command builds. Fails when a line is missing or repeated for each namespace, or when
    the notes change standard output."""
    mine = [{"namespace": ns, "status": "active", "role": "writer"} for ns in ("a", "b")]

    def server(**noted: Any) -> ScriptedServer:
        more = {"degraded": ["zz_part", "zz_other"]} if noted else {}
        return ScriptedServer(
            namespace_list_mine=[{"rows": mine}],
            knowledge_inspect=[{**INSPECT, **noted}, {**INSPECT, **more}],
        )

    for mode in ((), ("--json",)):
        wired(server())
        code, plain, err = docs(capsys, "recheck-hidden", *mode)
        assert code == 0 and "zz_" not in err and len(plain.splitlines()) == (2 if mode else 3)
        wired(server(**NOTED))
        assert docs(capsys, "recheck-hidden", *mode) == (
            0,
            plain,
            err + NOTES + "degraded: zz_other\n",
        )


def test_apply_prints_the_notes_of_the_count_it_ends_on(capsys: Any, wired: Wire) -> None:
    """`--apply` prints what a run left not checked from one read of the counts: that
    answer's notes end the run. The answers of the jobs it opens and polls are not
    printed, so their notes are not either."""
    wired(
        ScriptedServer(
            knowledge_list=[_listed("a.docx")],
            knowledge_ingest=[{**_queued(1), "degraded": ["zz_job"]}],
            knowledge_ingest_status=[{"state": "ready", "degraded": ["zz_poll"]}],
            knowledge_inspect=[{**INSPECT, **NOTED}],
        )
    )
    code, out, err = docs(capsys, "recheck-hidden", "--namespace", "docs", "--apply")
    assert code == 0 and "still not checked: 3" in out.splitlines()[-1]
    assert err == NOTES


def test_the_help_names_the_other_command() -> None:
    import argparse

    from server.cli import maintenance

    assert "Not `loom reextract`" in cli_docs_hidden.DESCRIPTION
    root = argparse.ArgumentParser()
    maintenance._add_reextract_parser(root.add_subparsers())
    assert "`loom docs recheck-hidden`" in " ".join(root.format_help().split())
