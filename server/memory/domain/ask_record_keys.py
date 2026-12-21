"""The keys a `memory.ask` record answer cites in `memory_keys`:
`<prefix>:<namespace>[:<subject>]`, the prefix naming the kind of record and the
namespace the one that stores it. The answers that build them (`ask.records`, the
tracker's `ask_route`) and the assistant, which tells the kinds apart in a tool's
result (`agent._records_held`), take the prefixes from here."""

from __future__ import annotations

from typing import Literal

CODE_ITEM = "gh_item"  # an issue or pull request of the code namespace's items
CODE_PR = "code_pr"  # a pull request of the code namespace
TRACKER_ITEM = "tracker_item"  # the tracker's record of a numbered item
TRACKER_FLAKY = "tracker_flaky"
TRACKER_RELEASE = "tracker_release"
TRACKER_COMPONENT = "tracker_component"
TRACKER_INTENT = "qa_"  # followed by the name of the catalogue intent answered

_CODE = frozenset({CODE_ITEM, CODE_PR})
_TRACKER = frozenset({TRACKER_ITEM, TRACKER_FLAKY, TRACKER_RELEASE, TRACKER_COMPONENT})


def record_key(prefix: str, namespace: str, *subject: object) -> str:
    return ":".join([prefix, namespace, *(str(part) for part in subject)])


def record_kind(key: str) -> Literal["code", "tracker"] | None:
    """The kind of record `key` cites: `code` for the code namespace's items and pull
    requests, `tracker` for a tracker's records; None for a key of neither form. The kinds
    are `endpoint_posture.RecordKind`'s, written out since a domain module does not import
    `server.llm`; the type of `agent._records_held` has mypy check each is one of them."""
    prefix = key.partition(":")[0]
    if prefix in _CODE:
        return "code"
    if prefix in _TRACKER or (
        prefix.startswith(TRACKER_INTENT) and len(prefix) > len(TRACKER_INTENT)
    ):
        return "tracker"
    return None
