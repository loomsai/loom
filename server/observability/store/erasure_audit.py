"""Which erasure rows of `loom.audit_log` filed under `-` a reader with hidden namespaces
may see: an erasure that spans namespaces files its rows there, with its namespaces in
the subject, so the column filter every reader applies never reaches them."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.ch_params import has_one_of
from server.core.principals import COLLECTION_PREFIX

# The rows a saga writes, each under its erasure id as `request_id`. `erasure.started`
# comes first, and its subject's `scope_value` names the saga's namespaces.
SAGA_EVENTS = (
    "erasure.started",
    "erasure.completed",
    "erasure.failed",
    "erasure.recovered",
    "erasure.abandoned",
)
_SCOPE_TYPE = "JSONExtractString(subject, 'scope_type')"
_SCOPE_VALUE = "JSONExtractString(subject, 'scope_value')"
_STARTED_NAMES = f"JSONExtract({_SCOPE_VALUE}, 'namespaces', 'Array(String)')"
# A speaker request's own row keeps its scope's summary under `scope`; a speaker preview's
# row names its namespaces at the top.
_REQUEST_NAMES = "JSONExtract(JSONExtractString(subject, 'scope'), 'namespaces', 'Array(String)')"
_PREVIEW_NAMES = "JSONExtract(subject, 'namespaces', 'Array(String)')"
# An export's record keeps a namespace list as the names the export read,
# `{"namespaces": [...]}`. A build N-1 replica's record keeps the list as sent, an array
# or an object, and a stored value that is no JSON list is read as one namespace's name.
_EXPORTED_NAMES = (
    f"arrayConcat([{_SCOPE_VALUE}], JSONExtract({_SCOPE_VALUE}, 'Array(String)'),"
    f" JSONExtract({_SCOPE_VALUE}, 'namespaces', 'Array(String)'))"
)


def erasure_rows_shown(
    org: str, hidden: Sequence[str], collections: Sequence[str] | None
) -> tuple[str, dict[str, Any]]:
    """An AND term over `loom.audit_log`, and its parameters, for the erasure rows under
    `-` of a reader from whom an org-wide read hides the namespaces `hidden` and every
    collection but `collections` (None: it reads every one). A row shows where it names
    nothing hidden:

    - a saga's row where the `erasure.started` row of its erasure id names no namespace in
      `hidden`, nor, for a speaker saga, a collection the reader cannot read;
    - a speaker request's or a speaker preview's row by the namespaces its own subject
      names, the same way;
    - a namespace-list export's record by the names it keeps, those the export read (a
      build N-1 replica's record: the list as sent, an array or an object, and a value
      that is no list as one name), by `hidden` alone, as the saga of such a list is shown;
    - a user's request, export or export record, and the record of an export of `-`
      itself, which name no namespace.

    Any other erasure row under `-` (a namespace, session or namespace-list request, or a
    namespace or namespace-list export, whose names its subject keeps only as a hash) shows
    only where `hidden` is empty. `["*"]`, a hidden set that could not be read, leaves out every
    erasure row under `-`."""
    if not hidden and collections is None:
        return "", {}
    under_dash = "namespace = '-' AND startsWith(event_type, 'erasure.')"
    if "*" in hidden:
        return f" AND NOT ({under_dash})", {}
    params: dict[str, Any] = {"erasure_org": org, "erasure_saga_events": list(SAGA_EVENTS)}

    def unreadable(names: str) -> str:
        """Where `names` holds a collection the reader cannot read."""
        return (
            f"arrayExists(n -> startsWith(n, {{erasure_col_prefix:String}})"
            f" AND NOT has({{erasure_col_readable:Array(String)}}, n), {names})"
        )

    def unshown(names: str, *, speaker: bool) -> str:
        """Where `names` holds a hidden namespace, or for a speaker scope a collection the
        reader cannot read, as `erasure.list` leaves such a saga out."""
        terms = []
        if hidden:
            named, bound = has_one_of(names, hidden, "erasure_hidden")
            params.update(bound)  # every term binds the one set
            terms.append(named)
        if speaker and collections is not None:
            terms.append(unreadable(names))
        return f"({' OR '.join(terms)})" if terms else "0"

    started = f"NOT {unshown(_STARTED_NAMES, speaker=False)}"
    if collections is not None:
        params["erasure_col_prefix"] = COLLECTION_PREFIX
        params["erasure_col_readable"] = list(collections)
        started += f" AND NOT ({_SCOPE_TYPE} = 'speaker' AND {unreadable(_STARTED_NAMES)})"
    # Each kind: (the condition that selects its rows, the condition under which one shows).
    kinds = [
        (
            "event_type IN {erasure_saga_events:Array(String)}",
            "request_id IN (SELECT request_id FROM loom.audit_log"
            " WHERE org = {erasure_org:String} AND namespace = '-'"
            f" AND event_type = 'erasure.started' AND {started})",
        ),
        (
            f"event_type = 'erasure.request' AND {_SCOPE_TYPE} = 'speaker'",
            f"NOT {unshown(_REQUEST_NAMES, speaker=True)}",
        ),
        ("event_type = 'erasure.speaker_preview'", f"NOT {unshown(_PREVIEW_NAMES, speaker=True)}"),
        (
            f"event_type = 'erasure.exported' AND {_SCOPE_TYPE} = 'namespace_list'",
            f"NOT {unshown(_EXPORTED_NAMES, speaker=False)}",
        ),
        (
            "event_type IN ('erasure.request', 'erasure.export', 'erasure.exported')"
            f" AND {_SCOPE_TYPE} = 'user_id'",
            "1",
        ),
        (
            f"event_type = 'erasure.exported' AND {_SCOPE_TYPE} = 'namespace'"
            f" AND {_SCOPE_VALUE} = '-'",
            "1",
        ),
    ]
    shown = " OR ".join(f"(({rows}) AND {when})" for rows, when in kinds)
    if not hidden:
        shown += " OR NOT (" + " OR ".join(f"({rows})" for rows, _ in kinds) + ")"
    return f" AND NOT ({under_dash} AND NOT ({shown}))", params


__all__ = ["SAGA_EVENTS", "erasure_rows_shown"]
