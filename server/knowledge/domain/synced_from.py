"""What the combined search tool prints of a knowledge hit's document: its title, link
and source date on the hit's own line, above the hits the rule on which to cite, and
under a hit of an imported copy (`synced_from`: an assigned source's upload or an MCP
worker copy) where the copy came from. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from server.core.datetimes import ago, as_aware_utc

# A name or an id on the line, at most; the structured hit carries it whole.
_SHOWN_CHARS = 200  # not a setting: the width of one value in the tool's text

# Names the two parts a hit's line prints, the link and the address in brackets; said
# in the answer because a compact listing keeps only a description's first paragraph.
HITS_HEADER = "Knowledge hits: cite a hit by its link when it has one, else by its [source_uri]."


def _one_line(value: Any) -> str:
    """A stored value on one line: the host chose it, so it starts no line of its own."""
    return " ".join(str(value or "").split())


def _cut(text: str) -> str:
    return text if len(text) <= _SHOWN_CHARS else text[:_SHOWN_CHARS] + "…"


def _checked(synced_at: Any, now: datetime) -> str:
    try:
        at = as_aware_utc(datetime.fromisoformat(str(synced_at))) if synced_at else None
    except ValueError:
        at = None
    if at is None:
        return "last check unknown"
    return f"checked {ago(max(0, int((now - at).total_seconds())))}"


def document_part(hit: Mapping[str, Any]) -> str:
    """`<title> (<source_link>, <date>)` of a hit's document, each part left out when
    the hit has none: the title on one line, the link a reader opens and the day its
    source last changed (the structured hit carries the whole time)."""
    title = _cut(_one_line(hit.get("title")))
    link = _one_line(hit.get("source_link"))
    day = _one_line(hit.get("source_modified_at"))[:10]
    at_source = ", ".join(part for part in (link, day) if part)
    return " ".join(part for part in (title, f"({at_source})" if at_source else "") if part)


def imported_line(synced: Mapping[str, Any], now: datetime) -> str:
    """`imported from <name>, checked <age>; current document: id <id>`: the copy's
    source, how old the copy's text is at most (`synced_at`: an assigned source's last
    verified turn, an MCP worker copy's last read that matched its text), and the id the
    host's own read tool takes for the current document. The document's link is on the
    hit's own line."""
    return (
        f"imported from {_cut(_one_line(synced.get('name')))}, "
        f"{_checked(synced.get('synced_at'), now)}; "
        f"current document: id {_cut(_one_line(synced.get('document_id')))}"
    )


__all__ = ["HITS_HEADER", "document_part", "imported_line"]
