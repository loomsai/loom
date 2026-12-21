"""The tracker's failure values: a read that could not be served, and one the
source holds nothing for."""

from __future__ import annotations


class TrackerUnavailable(RuntimeError):
    """The read could not be served: unconfigured, breaker open, timed out,
    kill switch off, or a restricted namespace without its restricted row."""


class NotProvided(TrackerUnavailable):
    """The source does not hold what the read needs (`lacking`: a table it
    does not provide, or a column it reads as a default), so the read answers
    nothing true. `tracker.answer` states the section `not_provided`; a caller
    that does not tell the two apart answers as for an unavailable read."""

    def __init__(self, lacking: list[str], message: str = "") -> None:
        super().__init__(message or ", ".join(lacking))
        self.lacking = lacking


class AudienceRequired(NotProvided):
    """A restricted namespace whose declared audience does not reach the read:
    `lacking` is `["audience"]` when it declares none, or `audience:<table>` for
    each table its audience does not cover. The message names where a namespace
    admin declares one."""

    def __init__(self, lacking: list[str], message: str) -> None:
        super().__init__(lacking, message)
