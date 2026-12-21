"""Minimal client for a project tracker's documents, read over its GraphQL API with
an API key. Every request draws from the upstream budget of the scope its entry point
opened (`server.clients.upstream_draw`) and reports its answer; a refused draw is
`RateLimited`. The operator's tracker feed, which holds no source credential and paces
its own pages, sends through `graphql_undrawn`.

The key goes in the `Authorization` header as it is (the tracker's API keys take
no `Bearer` prefix). The host is a constant here, and every id travels as a
GraphQL variable, never inside the query text.

Errors carry the HTTP status and the error's type, never the response body, which
can name documents or the tracker's own hosts. The API reports most failures as
GraphQL errors, often with HTTP 200 or 400, so each error's `extensions.code` and
`extensions.type` are read as well as the status: a rate limit raises `RateLimited`
(a 429, or any error typed `ratelimited`), a refused key `CredentialRefused`, the
tracker's own not-found error `NotFound` (an answer that merely lacks the object is
a `LinearError`, never evidence of absence), an answer over the caller's size bound
`TooLarge`, and any other failure `LinearError`. An answer with any GraphQL error
raises, so a listing is never taken from a partial answer. Nothing here retries: the
sync worker's next pass is the retry. The errors are this client's own, not those of
`server.clients._vendor`: they carry the GraphQL error's type, which says more than
the status.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from server.clients import upstream_draw
from server.clients._checked_access import CheckedAccess, Credential
from server.clients._http import get_client
from server.core.capped_body import read_capped
from server.settings import settings

_GRAPHQL_URL = "https://api.linear.app/graphql"
# Nodes per page (documents, projects by short id, or the feed's issues and comments): the
# API's own default page size.
PAGE_SIZE = 50  # not a setting: the API's page size, the same on every deployment
# Seconds between listing pages, so a long list stays under the API's hourly
# request limit per key.
PAGE_PACE_S = 0.5  # not a setting: the API's limit, the same on every deployment
pause = asyncio.sleep  # the pause between pages; a test replaces it here alone
# A bound on one listing page's answer (50 nodes of ids, titles, stamps and links).
_PAGE_MAX_BYTES = 4 * 1024 * 1024  # not a setting: far above any real page
# The tracker's ids are UUIDs.
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_KEY_RE = re.compile(r"[\x21-\x7e]{8,512}")

_PROJECT_DOCUMENTS = """
query ProjectDocuments($id: String!, $first: Int!, $after: String) {
  project(id: $id) {
    id
    documents(first: $first, after: $after) {
      nodes { id title updatedAt url createdAt creator { displayName } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Projects by the short id their links carry, a page of them at a time.
_PROJECTS_BY_SLUG = """
query ProjectsBySlug($slugs: [String!]!, $first: Int!) {
  projects(filter: { slugId: { in: $slugs } }, first: $first) {
    nodes { id slugId }
  }
}
"""

_DOCUMENT = """
query Document($id: String!) {
  document(id: $id) { id content updatedAt url }
}
"""

_SEARCH_DOCUMENTS = """
query SearchDocuments($term: String!, $first: Int!, $projects: [ID!]!) {
  searchDocuments(term: $term, first: $first, includeArchived: false,
                  includeComments: false, filter: {project: {id: {in: $projects}}}) {
    nodes { id title url trashed archivedAt project { id } }
  }
}
"""

_DOCUMENT_STATE = """
query DocumentState($id: String!) {
  document(id: $id) { id trashed archivedAt project { id } updatedAt url }
}
"""

_PROJECT_TEAMS = """
query ProjectTeams($id: String!, $first: Int!, $after: String) {
  project(id: $id) {
    teams(first: $first, after: $after) {
      nodes { id }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

_TEAM_MEMBERS = """
query TeamMembers($id: String!, $first: Int!, $after: String) {
  team(id: $id) {
    members(first: $first, after: $after, includeDisabled: true) {
      nodes { id email active }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


class LinearError(RuntimeError):
    """`reason` is a short label for what failed (`http_500`, `not_found`,
    `graphql_internal_error`); `status` is the HTTP status the tracker answered, 0
    when it gave none (a network error, a bound passed here); `kind` is the first
    `extensions.type` or `extensions.code` among the errors, lower-cased with `_` as
    a space, '' when there was none."""

    def __init__(self, what: str, reason: str, *, status: int = 0, kind: str = "") -> None:
        super().__init__(f"{what}: {reason}")
        self.reason = reason
        self.status = status
        self.kind = kind

    @property
    def refused(self) -> bool:
        """The tracker refused this request, as opposed to failing to answer: by
        the GraphQL error's type when it gave one (it answers most errors with a
        400, its internal errors too), else by a 4xx status."""
        return self.kind in _REFUSED_KINDS if self.kind else 400 <= self.status < 500


class RateLimited(LinearError):
    pass


class CredentialRefused(LinearError):
    pass


class NotFound(LinearError):
    pass


class TooLarge(LinearError):
    pass


# GraphQL error types that say the request itself was refused.
_REFUSED_KINDS = {"forbidden", "invalid input", "feature not accessible", "user error"}


def valid_id(value: str) -> bool:
    """Whether `value` is an id the tracker hands out (a lower-case UUID)."""
    return bool(_ID_RE.fullmatch(value))


def valid_key(api_key: Credential) -> bool:
    """Whether `api_key` can be an API key: printable ASCII with no space, so it
    travels in a header unchanged."""
    if isinstance(api_key, CheckedAccess):
        return api_key.kind == "linear"
    return bool(_KEY_RE.fullmatch(api_key))


def _error_kinds(errors: list[Any]) -> list[str]:
    """Each GraphQL error's `extensions.type` and `extensions.code`, lower-cased with
    `_` read as a space (`RATELIMITED`, `AUTHENTICATION_ERROR`), in order."""
    kinds = []
    for error in errors:
        ext = error.get("extensions") if isinstance(error, dict) else None
        ext = ext if isinstance(ext, dict) else {}
        for key in ("type", "code"):
            if value := ext.get(key):
                kinds.append(str(value).lower().replace("_", " "))
    return kinds


def _not_found(errors: list[Any]) -> bool:
    """The tracker answers an id the key cannot see with `Entity not found`."""
    return any(
        isinstance(e, dict) and str(e.get("message") or "").lower().startswith("entity not found")
        for e in errors
    )


def _errors(body: Any) -> list[Any]:
    errors = body.get("errors") if isinstance(body, dict) else None
    return errors if isinstance(errors, list) else []


def _raise_for(status: int, body: Any, what: str) -> None:
    errors = _errors(body)
    kinds = _error_kinds(errors)
    kind = kinds[0] if kinds else ""
    if status == 429 or "ratelimited" in kinds:
        raise RateLimited(what, "rate_limited", status=status, kind="ratelimited")
    if status == 401 or "authentication error" in kinds:
        raise CredentialRefused(what, "credential_refused", status=status, kind=kind)
    if _not_found(errors):
        raise NotFound(what, "not_found", status=status, kind=kind)
    if kind:
        # The error's own type says more than the status, which is often a 400.
        raise LinearError(what, f"graphql_{kind.replace(' ', '_')}", status=status, kind=kind)
    if status >= 400:
        raise LinearError(what, f"http_{status}", status=status)
    if errors:
        raise LinearError(what, "graphql_error", status=status)


async def graphql(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool = False,
) -> dict[str, Any]:
    """The `data` of one GraphQL request, drawn from the scope's upstream budget, its
    answer read up to `max_bytes`; an answer that is no success is an error. `strict`
    follows no redirect, as a checked credential does."""
    try:
        await upstream_draw.draw()
    except upstream_draw.BudgetDenied as e:
        raise RateLimited(what, "rate_limited", status=429, kind="ratelimited") from e
    return await _send_graphql(
        api_key, query, variables, what, max_bytes=max_bytes, strict=strict, drawn=True
    )


async def graphql_undrawn(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool = False,
) -> dict[str, Any]:
    """`graphql` with no draw and no report, for a caller that holds no source credential
    and paces itself: the operator's tracker feed alone."""
    return await _send_graphql(
        api_key, query, variables, what, max_bytes=max_bytes, strict=strict, drawn=False
    )


async def _send_graphql(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool,
    drawn: bool,
) -> dict[str, Any]:
    checked = api_key if isinstance(api_key, CheckedAccess) else None
    strict = strict or checked is not None
    if isinstance(api_key, str):
        api_key = api_key.strip()  # a pasted key often ends in a newline
    if not valid_key(api_key):
        raise CredentialRefused(what, "not_an_api_key")
    try:
        async with asyncio.timeout_at(checked.deadline if checked is not None else None):
            authorization = (
                await api_key.authorization(_GRAPHQL_URL)
                if isinstance(api_key, CheckedAccess)
                else api_key
            )
            async with get_client().stream(
                "POST",
                _GRAPHQL_URL,
                headers={"Authorization": authorization, "Content-Type": "application/json"},
                json={"query": query, "variables": variables},
                follow_redirects=False if strict else httpx.USE_CLIENT_DEFAULT,
            ) as resp:
                raw = await read_capped(resp, max_bytes)
            if checked is not None:
                await checked.check()
    except httpx.RequestError as e:
        raise LinearError(what, "unreachable") from e
    try:
        body = json.loads(raw) if raw is not None else None
    except ValueError:
        body = None
    if drawn:
        # The API answers a rate limit as a GraphQL error, often with a 200 or a 400:
        # the budget learns it as a 429.
        limited = resp.status_code == 429 or "ratelimited" in _error_kinds(_errors(body))
        await upstream_draw.observed(429 if limited else resp.status_code, resp.headers)
    if raw is None:
        raise TooLarge(what, "too_large")
    if resp.status_code < 400 and not resp.is_success:
        # A redirect is not the tracker's answer: its body names no error class.
        raise LinearError(what, f"http_{resp.status_code}", status=resp.status_code)
    _raise_for(resp.status_code, body, what)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise LinearError(what, "no_data", status=resp.status_code)
    return data


async def documents_page(
    api_key: Credential, project_id: str, *, after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of a project's documents (id, title, updatedAt, url) and the cursor
    of the next page, '' after the last. NotFound when the tracker says the key
    cannot see the project."""
    what = f"project {project_id}"
    variables: dict[str, Any] = {"id": project_id, "first": PAGE_SIZE}
    if after:
        variables["after"] = after
    data = await graphql(api_key, _PROJECT_DOCUMENTS, variables, what, max_bytes=_PAGE_MAX_BYTES)
    project = data.get("project")
    if not isinstance(project, dict):
        # Not the tracker's not-found error: no evidence the project is gone.
        raise LinearError(what, "no_project")
    connection = project.get("documents")
    if not isinstance(connection, dict):
        raise LinearError(what, "no_documents")
    nodes = [n for n in connection.get("nodes") or [] if isinstance(n, dict)]
    info = connection.get("pageInfo")
    if not isinstance(info, dict):
        # Without it there is no telling whether more pages follow.
        raise LinearError(what, "no_page_info")
    if not info.get("hasNextPage"):
        return nodes, ""
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or not cursor or cursor == after:
        # A next page with no cursor to reach it: the listing cannot be completed.
        raise LinearError(what, "no_cursor")
    return nodes, cursor


async def _acl_nodes(
    api_key: Credential,
    query: str,
    root: str,
    field: str,
    ident: str,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Read a complete bounded ACL connection; no partial page grants a reader."""
    cursor = ""
    seen: set[str] = set()
    found: list[dict[str, Any]] = []
    while True:
        data = await graphql(
            api_key,
            query,
            {"id": ident, "first": PAGE_SIZE, "after": cursor or None},
            "permissions",
            max_bytes=_PAGE_MAX_BYTES,
        )
        parent = data.get(root)
        connection = parent.get(field) if isinstance(parent, dict) else None
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        info = connection.get("pageInfo") if isinstance(connection, dict) else None
        if (
            not isinstance(nodes, list)
            or any(
                not isinstance(node, dict) or not valid_id(str(node.get("id"))) for node in nodes
            )
            or not isinstance(info, dict)
            or not isinstance(info.get("hasNextPage"), bool)
        ):
            raise LinearError("permissions", "invalid_connection")
        if len(found) + len(nodes) > limit or len(seen) >= limit:
            raise TooLarge("permissions", "too_many_entries")
        found.extend(nodes)
        if not info["hasNextPage"]:
            return found
        next_cursor = info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
            raise LinearError("permissions", "invalid_cursor")
        seen.add(next_cursor)
        cursor = next_cursor
        await pause(PAGE_PACE_S)


async def project_member_emails(api_key: Credential, project_id: str) -> tuple[str, ...]:
    """Only explicitly active members of the project's visible teams may match an ACL."""
    maximum = settings.knowledge_source_acl_max_entries
    teams = await _acl_nodes(api_key, _PROJECT_TEAMS, "project", "teams", project_id, limit=maximum)
    remaining = maximum - len(teams)
    emails: set[str] = set()
    for team in teams:
        members = await _acl_nodes(
            api_key, _TEAM_MEMBERS, "team", "members", team["id"], limit=remaining
        )
        remaining -= len(members)
        for member in members:
            email = member.get("email")
            if member.get("active") is True and isinstance(email, str) and email.strip():
                emails.add(email.strip().lower())
    return tuple(sorted(emails))


async def organization_id(api_key: Credential) -> str:
    """The credential's organization, for binding incoming notifications."""
    data = await graphql(
        api_key, "query { organization { id } }", {}, "push identity", max_bytes=4096
    )
    org = data.get("organization")
    value = org.get("id") if isinstance(org, dict) else None
    if not isinstance(value, str) or not value:
        raise LinearError("push identity", "no_organization")
    return value


async def project_documents(api_key: Credential, project_id: str) -> list[dict[str, Any]]:
    """Every document of a project, every page read and paced; a failure on any page
    raises."""
    found: list[dict[str, Any]] = []
    cursor = ""
    while True:
        nodes, cursor = await documents_page(api_key, project_id, after=cursor)
        found.extend(nodes)
        if not cursor:
            return found
        await pause(PAGE_PACE_S)


async def project_ids(api_key: Credential, slug_ids: list[str]) -> dict[str, str]:
    """{short id: project UUID} of the projects the key sees among `slug_ids`, the
    short ids a project's link carries; one the tracker does not answer for is
    left out. One page answers them: the ops bound a call well under it."""
    if len(slug_ids) > PAGE_SIZE:
        raise ValueError(f"at most {PAGE_SIZE} short ids in one lookup")
    data = await graphql(
        api_key,
        _PROJECTS_BY_SLUG,
        {"slugs": slug_ids, "first": PAGE_SIZE},
        "projects",
        max_bytes=_PAGE_MAX_BYTES,
    )
    projects = data.get("projects")
    nodes = projects.get("nodes") if isinstance(projects, dict) else None
    if not isinstance(nodes, list):
        # An answer without the list says nothing about which projects exist.
        raise LinearError("projects", "no_projects")
    found: dict[str, str] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        slug, project_id = str(node.get("slugId") or ""), str(node.get("id") or "")
        if slug in slug_ids and valid_id(project_id):
            found[slug] = project_id
    return found


def _checked(document_id: str) -> str:
    if not valid_id(document_id):
        raise ValueError("not a document id")
    return document_id


async def document(api_key: Credential, document_id: str, *, max_bytes: int) -> dict[str, Any]:
    """One document's Markdown `content`, `updatedAt` and `url`, its answer read up to
    `max_bytes`; NotFound when the tracker says the key cannot see it."""
    what = f"document {document_id}"
    data = await graphql(
        api_key, _DOCUMENT, {"id": _checked(document_id)}, what, max_bytes=max_bytes
    )
    doc = data.get("document")
    if not isinstance(doc, dict):
        # Not the tracker's not-found error: no evidence the document is gone.
        raise LinearError(what, "no_document")
    return doc


async def document_state(
    api_key: Credential, document_id: str, *, max_bytes: int = _PAGE_MAX_BYTES
) -> dict[str, Any]:
    """A document's `trashed`, `archivedAt`, `project`, `updatedAt` and `url`, without
    its content; NotFound when the key cannot see it."""
    what = f"document {document_id}"
    data = await graphql(
        api_key,
        _DOCUMENT_STATE,
        {"id": _checked(document_id)},
        what,
        max_bytes=max_bytes,
    )
    doc = data.get("document")
    if not isinstance(doc, dict):
        # Not the tracker's not-found error: no evidence the document is gone.
        raise LinearError(what, "no_document")
    return doc


async def search_documents(
    api_key: Credential, term: str, project_ids: list[str], *, first: int, max_bytes: int
) -> list[Any]:
    """Up to `first` documents in the given projects that match `term`, as raw nodes."""
    data = await graphql(
        api_key,
        _SEARCH_DOCUMENTS,
        {"term": term, "first": first, "projects": project_ids},
        "document search",
        max_bytes=max_bytes,
    )
    page = data.get("searchDocuments")
    nodes = page.get("nodes") if isinstance(page, dict) else None
    if not isinstance(nodes, list):
        raise LinearError("document search", "malformed_page")
    return nodes


__all__ = [
    "PAGE_PACE_S",
    "PAGE_SIZE",
    "CredentialRefused",
    "LinearError",
    "NotFound",
    "RateLimited",
    "TooLarge",
    "document",
    "document_state",
    "documents_page",
    "graphql",
    "graphql_undrawn",
    "pause",
    "project_documents",
    "project_ids",
    "search_documents",
    "valid_id",
    "valid_key",
]
