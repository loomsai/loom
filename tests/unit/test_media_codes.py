"""Every code an audio or video job can store has its text: a fixed one in
`media.CODE_TEXT`, a bound's text function (`too_large_text`, `too_long_text`), a wait's
`WAIT_TEXT`, or the run's own (`retrying` keeps the last error, an end after the retries
or a cancel says why), and `CODE_TEXT` holds no text a job never stores. The codes are read
from the code that stores them, so a new one without a text fails here. A bound's text
holds numbers and setting names only."""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Callable
from typing import Any

import pytest

from server.knowledge.api.models_discussion import TranscribedByOut
from server.knowledge.app import ingest, ingest_run
from server.knowledge.app import media as app_media
from server.knowledge.domain import media
from server.knowledge.domain.media import MediaCapabilities

# What a transcriber answers for media it does not transcribe (the extractor contract's
# refusals), which the job stores with Loom's text for the code.
TRANSCRIBER_CODES = frozenset(
    {
        "too_long",
        "no_speech",
        "corrupt",
        "format_mismatch",
        "unsupported_format",
        "resource_limit",
        "invalid_artifact",
    }
)
# Codes written by a text function, with the numbers of the bound that held.
BOUND_TEXTS = frozenset({"too_large", "too_long"})
# The run's own, each with the run's text: a retry keeps the last error, an end after the
# retries or a cancel says why.
RUN_CODES = frozenset({"retrying", "retries_exhausted", "cancelled"})
ROUTE = MediaCapabilities(
    speakers=True,
    word_times=True,
    word_confidence=True,
    languages=("*",),
    max_media_seconds=7_200,
    backend="local",
    model="transducer-0.6b-int8",
    profile="cpu",
    options=("language",),
)


def _failed_codes(fn: Callable[..., Any]) -> set[str]:
    """The literal codes `fn` raises JobFailed with, or assigns to a job's `ended` code."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    codes: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "JobFailed"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            codes.add(node.args[0].value)
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "ended" for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and node.value.value
        ):
            codes.add(node.value.value)
    return codes


STORED = (
    set().union(
        *map(
            _failed_codes,
            (
                ingest_run._transcribe_once,
                ingest_run._media_call,
                ingest_run._hand_on,
                ingest_run._watched,
                ingest_run._media_converted,
                app_media.admit,
                app_media.stored_upload,
                ingest._queue_media,
            ),
        )
    )
    | TRANSCRIBER_CODES
    | RUN_CODES
)


def test_the_codes_are_read_from_the_code_that_stores_them() -> None:
    assert {"no_extractor", "too_large", "stt_unpriced", "original_gone", "no_speech"} <= STORED
    assert {"transcript_gone", "invalid_artifact", "cancelled"} <= STORED


@pytest.mark.parametrize("code", sorted(STORED))
def test_every_code_a_media_job_stores_has_its_text(code: str) -> None:
    if code in RUN_CODES:
        assert code not in media.CODE_TEXT  # the run's own text, never a fixed one
    else:
        assert code in media.CODE_TEXT or code in BOUND_TEXTS


def test_the_fixed_texts_are_those_of_codes_a_media_job_stores() -> None:
    assert set(media.CODE_TEXT) <= STORED


def test_every_wait_has_its_text() -> None:
    assert set(media.WAIT_TEXT) == set(media.Waits)
    assert not set(media.Waits) & set(media.CODE_TEXT)  # a wait never ends a job


def test_no_text_holds_a_placeholder_left_unfilled() -> None:
    texts = [
        *media.CODE_TEXT.values(),
        *media.WAIT_TEXT.values(),
        media.too_large_text(3 * 1024**3, 2 * 1024**3),
        media.too_long_text(7_200, 14_400, ROUTE),
    ]
    assert not [t for t in texts if "{" in t or "}" in t]


def test_an_uploads_too_large_text_names_what_its_owner_can_do() -> None:
    text = media.too_large_text(3 * 1024**3, 2 * 1024**3)
    assert text.startswith("the file is 3,072 MiB, larger than the 2,048 MiB")
    assert "export the audio only" in text and "recording source" in text


def test_the_transcribers_own_byte_bound_names_no_setting() -> None:
    """A too_large the transcriber's max_bytes met is not knowledge_stt_max_media_bytes's."""
    assert "knowledge_stt" not in media.CODE_TEXT["too_large"]
    assert "max_bytes it declares" in media.CODE_TEXT["too_large"]


def test_an_ended_jobs_text_asks_for_a_new_upload() -> None:
    """A job's end releases its media upload, so a text that asks for the file again never
    asks for that upload to be ingested again."""
    for code in ("transcript_gone", "no_extractor", "stt_unpriced"):
        assert media.CODE_TEXT[code].endswith("upload the file again and ingest it")
    assert media.UNQUEUED_TEXT.endswith("upload the file again and ingest it")


def test_too_long_names_both_bounds_and_which_held() -> None:
    text = media.too_long_text(7_200, 14_400, ROUTE)
    assert "7,200 s (2 h)" in text
    assert "knowledge_stt_max_media_seconds (14,400 s)" in text
    assert "transcriber's max_media_seconds (7,200 s)" in text


def test_a_transcriber_is_named_by_its_backend_model_and_losses_alone() -> None:
    assert set(TranscribedByOut.model_fields) == {"backend", "model", "lost"}
