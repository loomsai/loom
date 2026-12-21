"""Pasted links to a document store's folders, files, pages and projects, turned
into a source's items (`knowledge.source.parse_links`, and the `links` of add and
update), and a link to one document turned into the addresses it may be stored at
(`document_addresses`). Pure: no request to any store, so a link is read by its form
alone.

A link of another host, with no id, or to something the sync does not read (a
spreadsheet, a single issue, a Slack message or direct message) is `unreadable`, with
the reason.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from server.core.errors import BadConfigError
from server.knowledge.domain import slack
from server.knowledge.domain.sources import parse_items

_DRIVE_FOLDER_RE = re.compile(r"/drive(?:/u/\d+)?(?:/mobile)?/folders/([^/]+)")
_DRIVE_FILE_RE = re.compile(r"/file(?:/u/\d+)?/d/([^/]+)")
_DOCS_RE = re.compile(
    r"(?:/a/[^/]+)?/(document|presentation|spreadsheets|forms|drawings)(?:/u/\d+)?/d/([^/]+)"
)
_NOTION_ID_RE = re.compile(r"(?:^|-)([0-9a-fA-F]{32})$")
_LINEAR_RE = re.compile(r"/[^/]+/(project|issue|document|team|view)/([^/]+)")
_LINEAR_SLUG_RE = re.compile(r"(?:.*-)?([0-9a-f]{12})")
_DOCS_UNREAD = {"spreadsheets": "a spreadsheet", "forms": "a form", "drawings": "a drawing"}
_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
_GOOGLE_DOCS = {"document", "presentation"}

# The hosts each kind's links live on; an entry with a leading dot names every subdomain
# of the domain after the dot, and not that domain itself. Links read as items, and a
# source card's links, take these hosts.
KIND_HOSTS: dict[str, tuple[str, ...]] = {
    "gdrive": ("drive.google.com", "docs.google.com"),
    "notion": ("notion.so", "www.notion.so", ".notion.site"),
    "linear": ("linear.app",),
    "slack": (".slack.com",),
}

MAX_SLACK_TEAMS = 20  # not a setting: the Slack workspaces one namespace's sources read
# Not a setting: the candidates one value names, its link forms and two Slack addresses
# for each workspace.
MAX_DOCUMENT_ADDRESSES = 6 + 2 * MAX_SLACK_TEAMS


@dataclass(frozen=True)
class ParsedLink:
    """One link: the item it names and the source kind that reads it, or why not."""

    link: str
    kind: str = ""
    item: dict[str, Any] = field(default_factory=dict)
    unreadable: str = ""


def parse_links(links: list[str]) -> list[ParsedLink]:
    """Each link, in order, as an item or an `unreadable` reason."""
    return [_parse(link) for link in links]


def kind_of_host(host: str) -> str:
    """The kind whose links live on `host` (`KIND_HOSTS`), '' for none."""
    for kind, hosts in KIND_HOSTS.items():
        if any(host.endswith(h) if h.startswith(".") else host == h for h in hosts):
            return kind
    return ""


def _parse(link: str) -> ParsedLink:
    text = link.strip()
    if not text:
        return ParsedLink(link, unreadable="not a link")
    if "://" not in text:
        text = "https://" + text
    try:
        url = urlsplit(text)
    except ValueError:
        return ParsedLink(link, unreadable="not a link")
    host = (url.hostname or "").lower()
    if url.scheme not in ("https", "http"):
        return ParsedLink(link, unreadable="not a web link")
    path = url.path.rstrip("/")
    query = parse_qs(url.query)
    reads = kind_of_host(host)
    if reads == "gdrive":
        found = _drive(path) if host == "drive.google.com" else _docs(path)
    elif reads == "notion":
        found = _notion(path, query)
    elif reads == "linear":
        found = _linear(path)
    elif reads == "slack":
        found = _slack(text)
    else:
        return ParsedLink(link, unreadable=f"{host or 'no host'}: not a store a source reads")
    if isinstance(found, str):
        return ParsedLink(link, unreadable=found)
    kind, item = found
    try:
        [checked] = parse_items(kind, [item])
    except BadConfigError as e:
        return ParsedLink(link, unreadable=e.message.removeprefix("items[0]."))
    return ParsedLink(link, kind=kind, item=checked)


def _drive(path: str) -> tuple[str, dict[str, Any]] | str:
    if m := _DRIVE_FOLDER_RE.fullmatch(path):
        return "gdrive", {"type": "folder", "id": m.group(1)}
    if m := _DRIVE_FILE_RE.match(path):
        return "gdrive", {"type": "file", "id": m.group(1)}
    if path == "/open":
        return "an open link names a folder or a file alike; copy the link of the one you mean"
    return "a shared-folder link with no folder or file id"


def _docs(path: str) -> tuple[str, dict[str, Any]] | str:
    m = _DOCS_RE.match(path)
    if not m:
        return "a document link with no id"
    if m.group(1) in _DOCS_UNREAD:
        return f"{_DOCS_UNREAD[m.group(1)]}: the sync reads documents, slides and files"
    if m.group(2) == "e":
        return "a published copy; link the document itself"
    return "gdrive", {"type": "file", "id": m.group(2)}


def _notion(path: str, query: dict[str, list[str]]) -> tuple[str, dict[str, Any]] | str:
    # A page opened beside its database carries the page in `p`.
    peeked = query.get("p", [""])[0]
    if m := _NOTION_ID_RE.fullmatch(peeked):
        return "notion", {"type": "page", "id": m.group(1)}
    last = path.rsplit("/", 1)[-1]
    m = _NOTION_ID_RE.search(last)
    if not m:
        return "a page-store link with no page id"
    # A database's link opens one of its views.
    item_type = "database" if query.get("v") else "page"
    return "notion", {"type": item_type, "id": m.group(1)}


def _linear(path: str) -> tuple[str, dict[str, Any]] | str:
    m = _LINEAR_RE.match(path)
    if not m:
        return "a tracker link with no project"
    if m.group(1) in ("team", "view"):
        return f"a {m.group(1)} link: link one of its projects"
    if m.group(1) != "project":
        return f"a single {m.group(1)}: the sync reads a project's documents; link the project"
    slug = _LINEAR_SLUG_RE.fullmatch(m.group(2).lower())
    if not slug:
        return "a project link with no project id"
    return "linear", {"type": "project", "slug_id": slug.group(1)}


def _slack(url: str) -> tuple[str, dict[str, Any]] | str:
    link = slack.parse_link(url)
    if isinstance(link, str):
        return link
    if link.ts:
        return (
            "a message link; link the channel (…/archives/C…), or exclude the thread with an "
            "exclusion rule"
        )
    return "slack", {"type": "channel", "id": link.channel_id}


def slack_link_addresses(link: str, team_id: str) -> tuple[str, ...]:
    """The addresses a message permalink may name in workspace `team_id`: its thread's,
    then its UTC day's channel-day, since only the store knows which form holds it. A
    reply's permalink names its thread through `thread_ts`. () for a channel link, a
    refused link, another workspace's link and a team id that is no workspace's."""
    parsed = slack.parse_link(link.strip())
    if isinstance(parsed, str) or not parsed.ts or not _TEAM_ID_RE.fullmatch(team_id):
        return ()
    if parsed.team_id and parsed.team_id != team_id:
        return ()
    at = slack.parse_ts(parsed.ts)
    if at is None:
        return ()
    return (
        slack.thread_address(team_id, parsed.channel_id, parsed.thread_ts or parsed.ts),
        slack.day_address(team_id, parsed.channel_id, at.date()),
    )


def is_slack_message_link(value: str) -> bool:
    """Whether `value` is a link to one Slack message, which only a workspace's team id
    turns into an address."""
    link = slack.parse_link(value.strip())
    return not isinstance(link, str) and bool(link.ts)


def document_addresses(value: str, *, slack_team_ids: Sequence[str] = ()) -> list[str]:
    """The addresses `value` may name a stored document by, most likely first, each once,
    MAX_DOCUMENT_ADDRESSES at most: the value as typed, a web link without its query and
    fragment (`source_sync.source_uri_of`), a Docs or Slides link's `/edit` and `/view`
    forms, a Drive file link's `/view` and `/edit` forms, and a Slack message link's
    thread and channel-day addresses in each workspace of `slack_team_ids`. A person
    pastes any form of a link, while a document and its audit rows hold the stored one.
    A Zoom link maps to nothing more: no link a person holds names a transcript's
    recording instance."""
    typed = value.strip()
    found = [typed, _without_query(typed)]
    found += _google_forms(typed)
    for team_id in slack_team_ids[:MAX_SLACK_TEAMS]:
        found += slack_link_addresses(typed, team_id)
    return [a for a in dict.fromkeys(found) if a][:MAX_DOCUMENT_ADDRESSES]


def _without_query(value: str) -> str:
    """A web link without its query and fragment; '' for any other value, whose `?` or
    `#` may be part of a stored address (`notes/what?.md`)."""
    scheme = value.partition("://")[0].lower()
    return value.split("#", 1)[0].split("?", 1)[0] if scheme in ("http", "https") else ""


def _google_forms(link: str) -> list[str]:
    """A Docs or Slides link's stored forms, then a Drive file link's; [] for any other."""
    try:
        url = urlsplit(link if "://" in link else f"https://{link}")
    except ValueError:
        return []
    host, path = (url.hostname or "").lower(), url.path.rstrip("/")
    if host == "docs.google.com" and (m := _DOCS_RE.match(path)) and m.group(1) in _GOOGLE_DOCS:
        base = f"https://docs.google.com/{m.group(1)}/d/{m.group(2)}"
        return [f"{base}/edit", f"{base}/view"]
    if host == "drive.google.com" and (m := _DRIVE_FILE_RE.match(path)):
        base = f"https://drive.google.com/file/d/{m.group(1)}"
        return [f"{base}/view", f"{base}/edit"]
    return []


__all__ = [
    "MAX_DOCUMENT_ADDRESSES",
    "MAX_SLACK_TEAMS",
    "ParsedLink",
    "document_addresses",
    "is_slack_message_link",
    "parse_links",
    "slack_link_addresses",
]
