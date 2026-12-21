"""The states in which an ingestion is open: a worker may take the job; the one open job
no cancel applies to, a published transcript's waiting to write its turn map; and the
failure that ends a job with its code."""

from __future__ import annotations

from typing import Any

OPEN_STATES = ("pending", "processing")
# The error_code of a published transcript's job waiting to write its turn map again
# (`ingest_run._map_later`).
TURN_MAP_RETRYING = "turn_map_retrying"


def published_waiting(job: dict[str, Any]) -> bool:
    """Whether the job published its revision and waits only to write its turn map: a
    cancel no longer applies to it, and its document is served."""
    return str(job["state"]) == "pending" and str(job["error_code"]) == TURN_MAP_RETRYING


class JobFailed(Exception):
    """The job cannot succeed as asked: `code` says why, for the status op. `bound` is the
    bound a `too_long` or `too_large` end of an audio or video job met, which its media
    record keeps (`media.resubmits`); None for every other end."""

    def __init__(self, code: str, message: str, *, bound: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.bound = bound
