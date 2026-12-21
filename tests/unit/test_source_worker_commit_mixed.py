"""A worker and a server one build apart on a commit's new fields. A worker sends the
reader's options and counts on a turn's last commit, `absence_cut` when the turn's time
cut its absence check and `absence_checked` when that check ran to its end, and on each
commit once its reader is bound the digest of its field profile, without asking the
server first: a server one build behind has no field
for any of them, so both transports serve the commit and name the keys in
`ignored_args`, and the turn lands. A worker one build behind sends none, and the server
stores its commit as before. A count inside `counts` that a server does not
declare is dropped, so a worker sends a new count before every server reads it, and one
a worker does not send reads 0."""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic import create_model

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check

_NEW = ("absence_checked", "absence_cut", "fields_digest", "reader_options", "reader_stats")
_COMMIT = OPERATIONS_BY_NAME["knowledge.source.worker.commit"]


def _behind(new: tuple[str, ...] = _NEW) -> Any:
    """The commit op as a server one build behind declares it: without the `new` fields."""
    fields: Any = {
        name: (field.annotation, field)
        for name, field in KnowledgeSourceWorkerCommitInput.model_fields.items()
        if name not in new
    }
    model = create_model(
        "KnowledgeSourceWorkerCommitInput",
        __config__=KnowledgeSourceWorkerCommitInput.model_config,
        **fields,
    )
    return dataclasses.replace(_COMMIT, input_model=model)


def _last_commit(**new: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "name": "docs",
        "claim": "w1.1.claim",
        "seq": 3,
        "checkpoint": "",
        "counts": {"listed": 4, "uploaded": 2},
        "done": True,
        "listing": "complete",
        "error": "",
        "observations": [],
        **new,
    }


def test_a_server_one_build_behind_serves_the_new_fields_and_names_them_ignored() -> None:
    """Fails when a server without the five fields refuses the commit before its
    handler (a close match for a field it has, which a write refuses, as `absence_cut`
    is beside `absence_checked`) or answers it without naming each key in
    `ignored_args`, so a worker could not tell what was dropped."""
    behind = _behind()
    assert not set(_NEW) & set(behind.input_model.model_fields)
    args = _last_commit(
        absence_checked=True,
        absence_cut=True,
        reader_options={
            "follow_redirects": "same_origin",
            "markdown_alternate": {"mode": "suffix"},
        },
        reader_stats={"redirects_followed": 1},
        fields_digest="ab" * 32,
    )
    assert arg_check.named_argument_error(behind, args) is None
    stored = behind.input_model.model_validate(args)
    assert not set(_NEW) & stored.model_dump().keys()
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1", next_due_s=900)
    body = arg_check.response_body(behind, args, answer)
    assert body["status"] == "ok"
    assert sorted(body["ignored_args"]) == list(_NEW) and "did_you_mean" not in body
    # This build reads them all, and names none.
    assert "ignored_args" not in arg_check.response_body(_COMMIT, args, answer)
    # A server that reads `absence_cut` alone serves `absence_checked` and names it.
    cut_only = _behind(("absence_checked",))
    checked = _last_commit(absence_checked=True)
    assert arg_check.named_argument_error(cut_only, checked) is None
    assert arg_check.response_body(cut_only, checked, answer)["ignored_args"] == ["absence_checked"]


def test_a_worker_one_build_behind_commits_as_before() -> None:
    """Fails when a commit without the new fields is refused, reads as one that reports
    options or counts, which would replace what an earlier turn stored, as one whose
    absence check was cut, which would keep a held retirement its listing cleared, as
    one whose absence check ran, which would clear a held retirement or a changed field
    profile's mark on a listing that judged no copy it did not name, or as one that
    names a field profile, which would mark a source whose profile did not change."""
    args = _last_commit()
    assert arg_check.named_argument_error(_COMMIT, args) is None
    commit = KnowledgeSourceWorkerCommitInput.model_validate(args)
    assert (commit.reader_options, commit.reader_stats, commit.absence_cut) == (None, None, False)
    assert (commit.fields_digest, commit.absence_checked) == (None, False)
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1")
    assert "ignored_args" not in arg_check.response_body(_COMMIT, args, answer)


def test_a_count_the_server_does_not_declare_is_dropped_and_one_not_sent_reads_0() -> None:
    """Fails when a commit whose counts carry a key the server does not declare is
    refused, which would fail every commit of a worker one build ahead, or keeps the
    key; or when a worker one build behind, which sends none of the field profile's
    counts, reads as one whose profile left something out."""
    args = _last_commit(counts={"listed": 4, "uploaded": 2, "later_count": 3})
    assert arg_check.named_argument_error(_COMMIT, args) is None
    sent = KnowledgeSourceWorkerCommitInput.model_validate(args).counts.model_dump()
    assert "later_count" not in sent and (sent["listed"], sent["uploaded"]) == (4, 2)
    behind = KnowledgeSourceWorkerCommitInput.model_validate(_last_commit()).counts
    profiled = ("fields_dropped", "redactions_domain", "redactions_mask", "redactions_drop")
    assert all(getattr(behind, name) == 0 for name in (*profiled, "profile_refused"))
