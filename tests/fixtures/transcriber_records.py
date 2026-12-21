"""Qualification records for the transcriber's tests, built for this checkout's build
with no model run: one that passes every floor, and the same with one row changed."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from loom_extractor.stt import qualify
from loom_extractor.stt.config import SttConfig


def passing(stt: SttConfig | None = None, **changes: Any) -> qualify.Record:
    """A record of this build whose every row clears its floor, with `changes` over it."""
    n = qualify.MIN_RECORDINGS
    rows = tuple(
        qualify.Measure(
            *key,
            value=1.0,
            lb=1.0 if floor == 1.0 else 0.99,
            ub=1.0,
            n=n,
            clusters=n,
            withheld="",
            matched_share=0.95 if key == qualify.WORD_TIMES else None,
            verdict="pass",
        )
        for key, floor in qualify.FLOORS.items()
    )
    record = qualify.Record(
        record_version=qualify.RECORD_VERSION,
        **qualify.build(stt or SttConfig()),
        held_out=qualify.HeldOut(
            sha256="a" * 64,
            file_sha256s=("b" * 64,),
            files=n,
            seconds=3_600.0,
            slices={"clean long-form": n},
        ),
        regression_sha256="c" * 64,
        measures=rows,
        rtf=qualify.Rtf(arch="x86_64", logical_cores=4, threads=2, value=0.5),
        failed=0,
    )
    return replace(record, **changes)


def with_row(record: qualify.Record, key: qualify.Key, **changes: Any) -> qualify.Record:
    """`record` with the row of `key` changed, or left out when `changes` is empty."""
    rows = tuple(
        replace(m, **changes) if m.key == key else m
        for m in record.measures
        if changes or m.key != key
    )
    return replace(record, measures=rows)
