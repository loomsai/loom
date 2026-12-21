"""What a quiet turn asks of the upstream, by kind of source, and how many sources one
sync pass polls at the defaults. Not a test file: the one place the stated numbers live.

A quiet turn is a turn of a source that already completed one, with no request waiting,
no full listing due and nothing changed upstream; it writes and retires nothing. For a
registered worker source it is the turn at which every stored copy is due and unchanged.
A request is every call the kind's scripted upstream records during that turn.

`requests` is counted by the case named `test_a_quiet_turn_sends_the_stated_number_of_requests`
beside each kind's fixture; `sources` is derived from it and the defaults
(`sources_a_pass_polls`), and the table under "What a quiet turn asks of the upstream" in
docs/architecture/document-sources.md states both
(tests/unit/test_source_quiet_turn_requests.py)."""

from __future__ import annotations

from dataclasses import dataclass

from server.clients import gdrive, linear, notion, slack
from server.knowledge.app import source_sync
from server.settings import Settings

# The seconds the derivation allows one request to answer, on top of its client's pace.
ROUND_TRIP_S = 1.0

SHARED_QUOTA = "knowledge_sources_max_per_namespace"
CONNECTED_QUOTA = "knowledge_connected_sources_max_per_namespace"


@dataclass(frozen=True)
class Kind:
    name: str
    # The requests of one quiet turn of the source its fixture builds, as counted.
    requests: int
    # The sources one pass polls at the defaults, as derived.
    sources: int
    # The pause between the kind's requests on one credential, read from its module: the
    # spacing of its upstream's documented rate, or the sleep between one walk's pages.
    pace_s: float
    # Whether the kind's turns run in the pass's first third, with the mirrored sources.
    mirrored: bool
    # The settings field that bounds how many such sources a namespace holds.
    quota: str


KINDS = (
    Kind("gdrive", 1, 176, gdrive.PAGE_PACE_S, False, SHARED_QUOTA),
    Kind("notion", 3, 74, 1 / notion.DOCUMENTED.rps, False, SHARED_QUOTA),
    Kind("linear", 2, 100, linear.PAGE_PACE_S, False, SHARED_QUOTA),
    Kind("recording", 2, 150, 0.0, False, SHARED_QUOTA),  # its client keeps no pace
    # The token check draws at the unknown-limit rate; the list of the app's channels and
    # leg 1's history page at one documented rate.
    Kind("slack", 3, 45, 1 / slack._DOCUMENTED["conversations.history"].rps, False, SHARED_QUOTA),
    Kind("crawl", 15, 5, gdrive.PAGE_PACE_S, True, SHARED_QUOTA),
    Kind("snapshot", 2, 75, 0.0, True, CONNECTED_QUOTA),  # the worker channel keeps no pace
    # Its two refreshes, and the one call that asks which resources the server named.
    Kind("selected_refresh", 3, 50, 0.0, True, CONNECTED_QUOTA),
)

# A source assigned to a worker subject is polled by no pass: its worker runs its turns.
# The calls a quiet requested turn makes on the upstream connection, the Loom operations
# the worker sends in that run (the last one a claim that finds no turn waiting), and the
# turns one run of the worker starts at most.
ASSIGNED_UPSTREAM_CALLS = 3
ASSIGNED_LOOM_OPS = 5
ASSIGNED_TURNS_A_RUN = 8


def by_name(name: str) -> Kind:
    return next(kind for kind in KINDS if kind.name == name)


def phase_seconds(mirrored: bool) -> float:
    """The least time a pass gives a kind's turns at the defaults: the pass starts no
    source after `_BUDGET_FRACTION` of its bound, mirrored sources have the first
    `_MIRROR_SHARE` of that and the others the rest."""
    budget = (
        Settings.model_fields["knowledge_source_sync_max_pass_seconds"].default
        * source_sync._BUDGET_FRACTION
    )
    share = source_sync._MIRROR_SHARE if mirrored else 1 - source_sync._MIRROR_SHARE
    return float(budget * share)


def sources_a_pass_polls(kind: Kind) -> int:
    """How many quiet sources of `kind` one pass polls: its time over the time one
    quiet turn takes, each request given `ROUND_TRIP_S` to answer plus the client's
    pace. A floor for sources of one credential in one process, not a measurement of
    any store's latency."""
    return int(phase_seconds(kind.mirrored) // (kind.requests * (kind.pace_s + ROUND_TRIP_S)))


def quota_of(kind: Kind) -> int:
    """The default of the settings field that bounds the kind's sources in a namespace."""
    return int(Settings.model_fields[kind.quota].default)
