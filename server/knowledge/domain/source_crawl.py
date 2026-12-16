"""Workspace selectors and complete crawl observations; identities remain provider-local."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from server.knowledge.domain.access_list import (
    UNREAD,
    AccessList,
    from_drive_permissions,
)

# not a setting: the selector wire protocol caps the total people at 2000.
MAX_PEOPLE = 2000
_EMAIL = re.compile(r"[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+")
type SubjectKind = Literal["person", "group"]


def email(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512 or not _EMAIL.fullmatch(value):
        raise ValueError("crawl address refused")
    return value.lower()


@dataclass(frozen=True, repr=False)
class Subject:
    kind: SubjectKind
    email: str

    def __repr__(self) -> str:
        return "Subject(<redacted>)"


@dataclass(frozen=True, repr=False)
class Options:
    directory_subject: str
    subjects: tuple[Subject, ...]

    def __repr__(self) -> str:
        return "Options(<redacted>)"

    @classmethod
    def parse(cls, value: Any) -> Options:
        if not isinstance(value, dict) or set(value) != {"directory_subject", "subjects"}:
            raise ValueError("crawl options refused")
        entries = value["subjects"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_PEOPLE:
            raise ValueError("crawl subjects refused")
        selected: list[Subject] = []
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"type", "email"}
                or entry["type"] not in ("person", "group")
            ):
                raise ValueError("crawl subject refused")
            subject = Subject(entry["type"], email(entry["email"]))
            if subject in selected:
                raise ValueError("duplicate crawl subject")
            selected.append(subject)
        return cls(email(value["directory_subject"]), tuple(selected))

    def stored(self) -> dict[str, Any]:
        return {
            "directory_subject": self.directory_subject,
            "subjects": [{"type": s.kind, "email": s.email} for s in self.subjects],
        }


@dataclass(frozen=True, repr=False)
class Person:
    customer: str
    id: str
    email: str
    aliases: tuple[str, ...]

    def __repr__(self) -> str:
        return "Person(<redacted>)"

    @property
    def addresses(self) -> frozenset[str]:
        return frozenset((self.email, *self.aliases))


@dataclass(frozen=True, repr=False)
class Expansion:
    customer: str
    people: tuple[Person, ...]
    # Each selected or nested group has the entire eligible transitive membership.
    groups: tuple[tuple[str, tuple[str, ...]], ...]

    def __repr__(self) -> str:
        return "Expansion(<redacted>)"


def crawl_access(person: Person, file: dict[str, Any]) -> AccessList:
    """Listing as a person grants nothing without ownership or an explicit permission."""
    raw = file.get("permissions")
    if raw is not None and (not isinstance(raw, list) or any(not isinstance(p, dict) for p in raw)):
        return UNREAD
    parsed = from_drive_permissions(raw)
    owners = file.get("owners")
    owned = isinstance(owners, list) and any(
        isinstance(owner, dict)
        and owner.get("me") is True
        and isinstance(owner.get("emailAddress"), str)
        and owner["emailAddress"].lower() in person.addresses
        for owner in owners
    )
    if parsed.unread:
        return AccessList(emails=(person.email,)) if owned else UNREAD
    # Keep actual provider ACLs, but do not invent an entry for a link-only reader.
    addresses = set(parsed.emails)
    if owned or person.addresses.intersection(parsed.emails):
        addresses.add(person.email)
    return AccessList(
        emails=tuple(addresses), groups=parsed.groups, domains=parsed.domains, anyone=parsed.anyone
    )


def union_access(left: AccessList, right: AccessList) -> AccessList:
    """Only positive observations widen a complete cycle's permission union."""
    if left.unread:
        return right
    if right.unread:
        return left
    return AccessList(
        emails=(*left.emails, *right.emails),
        groups=(*left.groups, *right.groups),
        domains=(*left.domains, *right.domains),
        anyone=left.anyone or right.anyone,
    )


@dataclass(frozen=True, repr=False)
class File:
    id: str
    metadata: dict[str, Any]
    access: AccessList
    presenters: tuple[str, ...]

    def __repr__(self) -> str:
        return "File(<redacted>)"


# The listed fields two observations of one revision must agree on.
_REVISION_FIELDS = ("modifiedTime", "mimeType", "webViewLink", "name")


def _revision(metadata: dict[str, Any]) -> str:
    """A file's revision order: Drive's modified time, which the listing reads."""
    return str(metadata.get("modifiedTime") or "")


class UnionTooLarge(ValueError):
    """The people's listings together reach more files than the crawl's bound."""


@dataclass(repr=False)
class Union:
    """Absence is meaningful only after every admitted person's full listing finishes."""

    expansion: Expansion
    maximum_files: int
    _done: set[str] = field(default_factory=set, init=False, repr=False)
    _files: dict[str, File] = field(default_factory=dict, init=False, repr=False)

    def __repr__(self) -> str:
        return "Union(<redacted>)"

    def __post_init__(self) -> None:
        if type(self.maximum_files) is not int or self.maximum_files <= 0:
            raise ValueError("crawl file bound refused")

    def admit(self, files: list[dict[str, Any]]) -> None:
        """Refuse a listing that would take the union past its bound, before any work on
        its files."""
        if len(set(self._files) | {str(file.get("id")) for file in files}) > self.maximum_files:
            raise UnionTooLarge("crawl union exceeds its file bound")

    def add(self, person: Person, files: list[dict[str, Any]]) -> None:
        """Add one person's whole listing."""
        if person not in self.expansion.people or person.id in self._done:
            raise ValueError("crawl listing is incomplete or changed")
        self.admit(files)
        observed: set[str] = set()
        next_files = dict(self._files)
        for file in files:
            identifier = file.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in observed:
                raise ValueError("crawl file identity is ambiguous")
            if not isinstance(file.get("modifiedTime"), str) or not file["modifiedTime"]:
                raise ValueError("crawl file revision is unavailable")
            observed.add(identifier)
            access = crawl_access(person, file)
            previous = next_files.get(identifier)
            # A single publication must not pair one revision's text with another's ACL, so a
            # file edited while the people are listed keeps only the newest revision and the
            # access of those who saw it; an older revision's observation is dropped.
            if previous is None or _revision(file) > _revision(previous.metadata):
                next_files[identifier] = File(identifier, dict(file), access, (person.id,))
            elif _revision(file) < _revision(previous.metadata):
                continue
            elif any(previous.metadata.get(k) != file.get(k) for k in _REVISION_FIELDS):
                raise ValueError("crawl file changed during its union")
            else:
                next_files[identifier] = File(
                    identifier,
                    previous.metadata,
                    union_access(previous.access, access),
                    (*previous.presenters, person.id),
                )
        self._files = next_files
        self._done.add(person.id)

    def complete(self) -> tuple[File, ...]:
        if self._done != {person.id for person in self.expansion.people}:
            raise ValueError("crawl union is incomplete")
        return tuple(self._files[key] for key in sorted(self._files))
