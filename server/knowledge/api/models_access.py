"""The wire form of one document's access list, as a worker sends it beside an upload:
who may read the document, as the upstream listed it when `checked_at` says. No error
echoes an entry."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, ConfigDict, Field, StringConstraints

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.access_list import AccessList, entry_count
from server.knowledge.domain.sources import AccessRefused

# One list's wire bound; `knowledge_source_acl_max_entries` refuses sooner.
ACCESS_ENTRIES_WIRE_MAX = 100_000  # not a setting: a bound on one request
# A list read up to this far ahead of the server's clock is the worker's clock, and is
# stored as read now.
CHECKED_AT_SKEW_S = 300  # not a setting: the clock skew a worker is allowed

_Email = Annotated[str, StringConstraints(min_length=1, max_length=320)]
_Domain = Annotated[str, StringConstraints(min_length=1, max_length=253)]
_Group = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class AccessListIn(ClosedModel):
    """Who may read one document, as the upstream listed it when `checked_at` says."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    emails: list[_Email] = Field(
        default_factory=list,
        max_length=ACCESS_ENTRIES_WIRE_MAX,
        fail_fast=True,
        description="Addresses that may read the document, each 1-320 characters.",
    )
    groups: list[_Group] = Field(
        default_factory=list,
        max_length=ACCESS_ENTRIES_WIRE_MAX,
        fail_fast=True,
        description="Upstream group names, each 1-256 characters; a group admits nobody "
        "until the source's memberships are known.",
    )
    domains: list[_Domain] = Field(
        default_factory=list,
        max_length=ACCESS_ENTRIES_WIRE_MAX,
        fail_fast=True,
        description="Mail domains whose verified addresses may read the document, each "
        "1-253 characters.",
    )
    anyone: bool = Field(False, description="Every signed-in reader may read the document.")
    checked_at: AwareDatetime = Field(
        ..., description="When the list was read upstream, ISO 8601 with an offset."
    )
    discoverability: Literal["owner", "named", "group", "org", "link", "public"] | None = Field(
        None,
        description="How the upstream shares the document: `org` (everyone of a domain) and "
        "`link` (anyone with its link) leave it out of search and listing for a reader no "
        "entry names, unless the source sets discover_org_wide; `public` keeps it in. "
        "Default: derived from the entries, `anyone` read as `link`.",
    )

    def to_domain(self, *, max_entries: int, now: datetime) -> AccessList:
        """The list as stored: AccessRefused `too_many_entries` past `max_entries`
        entries, and `checked_at` for a time more than CHECKED_AT_SKEW_S ahead of `now`.
        A time up to that far ahead is stored as `now`, always in UTC."""
        if (now - self.checked_at).total_seconds() < -CHECKED_AT_SKEW_S:
            raise AccessRefused("checked_at")
        access = AccessList(
            emails=tuple(self.emails),
            groups=tuple(self.groups),
            domains=tuple(self.domains),
            anyone=self.anyone,
            checked_at=min(self.checked_at, now).astimezone(UTC).isoformat(),
            discoverability=self.discoverability or "",
        )
        if entry_count(access) > max_entries:
            raise AccessRefused("too_many_entries")
        return access


__all__ = ["ACCESS_ENTRIES_WIRE_MAX", "CHECKED_AT_SKEW_S", "AccessListIn"]
