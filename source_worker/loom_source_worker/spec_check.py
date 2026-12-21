"""`loom-source-sync spec-check`: the offline checks of a read mapping, of a service
profile or of both, run before anything is recorded, qualified or approved.

    loom-source-sync spec-check [MAPPING] [--profile FILE]

It reads only the files it is given, needs no settings file, opens no connection and
never opens a file a profile names: a credential's path is held to be absolute, and is
not read. Each finding names the file, the JSON path of the key at fault, the reason and
a code, and never a value, since a spec is operator input and may hold a token pasted by
mistake. Exit 0 with each file's digest when nothing is found, 1 with a line a finding,
2 for a usage error or a file that cannot be read. `qualify` runs the same checks before
it builds a reader.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from pydantic import ValidationError

from . import service_backend
from ._startup import read_file
from ._syntax import WrittenTwice, canonical, key_path, walk
from .conformance.spec import Conformance
from .mapping import Mapping, digest, load
from .mapping_budget import (
    MAX_FOLLOW_UPS,
    MAX_LISTING_LEVELS,
    MAX_SPEC_BYTES,
    MappingRefused,
    NestedTooDeep,
    is_number,
    param_values,
    sent_values,
)
from .mapping_budget import Rule as BudgetRule
from .service_backend import PROFILE_BYTES, PROFILE_OWN_KEYS, Profile, ProfileRefused, parse_profile

PROG: Final = "loom-source-sync spec-check"
_DESCRIPTION: Final = (
    "Check a read mapping, a service profile or both, offline: the format, the complexity "
    "budget, and no credential written in either. Reads no settings file and opens no "
    "connection. Exit 0 with each file's digest, 1 with a line a finding, 2 for a usage "
    "error or a file that cannot be read."
)
# What each rule of the complexity budget asks of the key it names.
BUDGET: Final[dict[BudgetRule, str]] = {
    "size": f"a mapping holds at most {MAX_SPEC_BYTES:,} bytes",
    "version": "a version 1 mapping holds no key, JSON path or placeholder of version 2",
    "expressions": (
        "a path of the JSON path subset, a template with no template syntax, and only the "
        "placeholders this call may name"
    ),
    "read_only": "a call reads: a POST carries read_post, and a GraphQL body holds queries only",
    "pinned_tools": "a tool is pinned by its definition_sha256",
    "follow_up_count": f"at most {MAX_FOLLOW_UPS} follow-ups",
    "follow_up_hops": "a follow-up's $from names the fetch or the listing",
    "listing_levels": f"at most {MAX_LISTING_LEVELS} listing levels: the listing and its levels",
}
# A key that holds a credential: its name, lowercased with `-` and `_` dropped, is one of
# these or ends with one (`client_secret`, `X-Api-Key`, `secret_key`, `credentials`).
# Only a value written in the file counts, so a placeholder such as
# `{"$value": "cursor"}` and a path under another name (`credential_file`,
# `password_file`) do not.
_SECRET_NAMES: Final = (
    "secret",
    "secretkey",
    "password",
    "passwd",
    "token",
    "privatekey",
    "apikey",
    "accesskey",
    "authorization",
    "credential",
    "credentials",
)
# The start of a PEM block, in any case. It is looked for in every value of a document:
# no free text the format defines starts with one.
_PEM: Final = re.compile(r"-----begin", re.IGNORECASE)
# The start of an HTTP authorization scheme and its token, in any case. It is looked for
# under any key, but only in a value a request may carry: free text, such as a matcher's
# `text_prefix` or a live operation's `description`, may start with the scheme's name.
_SCHEME: Final = re.compile(r"(?:bearer|basic)\s+\S", re.IGNORECASE)
# A reader key whose text the reader matches against a page it read, and that no
# request carries.
_MATCHED_TEXT: Final = frozenset({"drop_leading_blockquote_prefix"})
_INLINE: Final = "a credential's value: name a file the operator mounts instead"
# The top-level key of a field profile, in a mapping and in a table profile, which the
# credential rules do not read. Its paths are the upstream record's: no request of a
# mapping carries one, and a table profile writes each kept top-level name into its
# fetch statement as a column, whose name is a plain identifier (`readers.table._NAME`)
# with no space or dash, so it can neither hold a scheme and its token nor start a PEM
# block. A field named like a credential, which a redaction is for, is no credential,
# and the profile's own check refuses any other value, naming an entry by its position
# and never its text.
_FIELDS: Final = "fields"


class Finding(NamedTuple):
    """One key a check refuses: its JSON path, the reason, and a code, `missing`,
    `invalid`, `too_large`, `credential_inline` or `budget:<rule>`."""

    path: str
    message: str
    code: str

    def line(self) -> str:
        return f"{self.path}: {self.message} ({self.code})"


_TOO_DEEP: Final = Finding("$", "the document nests too deep", "invalid")


def _json_path(where: str) -> str:
    """The JSON path of a key path: `$` at the root, which a key path leaves empty and
    a budget names `$`."""
    if where in ("", "$"):
        return "$"
    return f"${where}" if where.startswith("[") else f"$.{where}"


def _written(value: Any) -> bool:
    """Whether a value is written in the file: a string or a number, and no object."""
    if isinstance(value, str):
        return value != ""
    return is_number(value)


def _inline_credentials(value: Any, path: str) -> Iterator[Finding]:
    """Each key of a document named like a credential that holds a value written in it,
    and each value that starts a PEM block."""
    if isinstance(value, dict):
        for key, inner in value.items():
            at = key_path(path, key)
            name = key.lower().replace("-", "").replace("_", "")
            if name.endswith(_SECRET_NAMES) and _written(inner):
                yield Finding(at, _INLINE, "credential_inline")
            else:
                yield from _inline_credentials(inner, at)
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            yield from _inline_credentials(inner, f"{path}[{n}]")
    elif isinstance(value, str) and _PEM.match(value):
        yield Finding(path, _INLINE, "credential_inline")


def _call_values(document: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Each value a mapping's calls send upstream, with its JSON path: a value inside a
    call's template members, and a value the file writes for a live operation's `$param`
    placeholders."""
    for where, _kind, value in sent_values(document):
        yield _json_path(where), value
    for where, value in param_values(document):
        yield _json_path(where), value


def _reader_values(document: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Each value of a profile's reader keys, with its JSON path: the reader may send
    any of them upstream, except the text it matches against a page."""
    for key, value in document.items():
        if key not in PROFILE_OWN_KEYS and key not in _MATCHED_TEXT:
            yield from walk(value, key_path("$", key))


# The values of a document that a request may carry, by JSON path.
_Sent = Callable[[dict[str, Any]], Iterator[tuple[str, Any]]]


def _document(raw: bytes, sent: _Sent) -> tuple[Any, list[Finding]]:
    """The JSON document `raw` holds with its credential findings, or None and why
    there is none. A finding is a key named like a credential that holds a value written
    in it, a value that starts a PEM block, or a value a request may carry, as `sent`
    answers them, that starts with an authorization scheme and its token. A position is
    named, never the text at it, and the field profile, `fields`, is not read. A key
    written twice is read in its copy written last, as `json` reads it: the file fails on
    that key, and the copy the operator keeps is checked on the next run."""
    try:
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict):
            return document, list(_inline_credentials(document, "$"))
        read = {key: value for key, value in document.items() if key != _FIELDS}
        findings = list(_inline_credentials(read, "$"))
        findings += [
            Finding(where, _INLINE, "credential_inline")
            for where, value in sent(read)
            if isinstance(value, str) and _SCHEME.match(value)
        ]
        return document, findings
    except UnicodeDecodeError:
        return None, [Finding("$", "the file is not UTF-8 text", "invalid")]
    except json.JSONDecodeError as e:
        return None, [Finding("$", f"not JSON: {e.msg} at line {e.lineno}", "invalid")]
    except RecursionError:
        return None, [_TOO_DEEP]


def _located(
    loc: Sequence[int | str], document: Any, missing: bool, at: str
) -> tuple[str, tuple[str, str] | None]:
    """The JSON path a validation error's location names in `document`, whose own path
    is `at`, and the first union member it names on the way, as (the union's path, the
    member). A member is a part of the location that is no key and no index of the
    document; the last part of a `missing` error is the key the document lacks."""
    path, node, member = at, document, None
    for n, part in enumerate(loc):
        if isinstance(part, int):
            path = f"{path}[{part}]"
            node = node[part] if isinstance(node, list) and part < len(node) else None
        elif isinstance(node, dict) and (part in node or (missing and n == len(loc) - 1)):
            path, node = key_path(path, part), node.get(part)
        elif member is None:
            member = (path, part)
    return path, member


def _validation_findings(error: ValidationError, document: Any, at: str = "$") -> list[Finding]:
    """One finding an error in `document`, whose own path is `at`. Where every member
    of a union fails, pydantic reports each member's errors: only those of the member
    with the fewest are kept, so a call that is nearly an HTTP request is not also told
    everything a tool call lacks."""
    located = []
    for e in error.errors(include_url=False, include_input=False):
        missing = e["type"] == "missing"
        path, member = _located(e["loc"], document, missing, at)
        message = e["msg"].removeprefix("Value error, ")
        located.append((Finding(path, message, "missing" if missing else "invalid"), member))
    errors_of = Counter(member for _, member in located if member is not None)
    fewest: dict[str, int] = {}
    for (union, _), count in errors_of.items():
        fewest[union] = min(count, fewest.get(union, count))
    return [
        finding
        for finding, member in located
        if member is None or errors_of[member] == fewest[member[0]]
    ]


def _written_twice(e: WrittenTwice) -> Finding:
    """A key written twice, at its JSON path."""
    return Finding(_json_path(e.where), "a key written twice", "invalid")


def check_mapping(raw: bytes) -> tuple[Mapping | None, list[Finding]]:
    """The read mapping `raw` holds and every key of it that the format, the complexity
    budget or the credential rule refuses, by path: the mapping when there is none,
    None when there is one. A file over the budget's size is refused before any of it
    is parsed."""
    if len(raw) > MAX_SPEC_BYTES:
        return None, [Finding("$", BUDGET["size"], "too_large")]
    document, findings = _document(raw, _call_values)
    if document is None:
        return None, findings
    mapping = None
    try:
        mapping = load(raw)
    except MappingRefused as e:
        findings.append(Finding(_json_path(e.where), BUDGET[e.rule], f"budget:{e.rule}"))
    except WrittenTwice as e:
        findings.append(_written_twice(e))
    except ValidationError as e:
        findings += _validation_findings(e, document)
    except NestedTooDeep:
        findings.append(_TOO_DEEP)
    except ValueError as e:
        # Any other refusal of the format, which names no value.
        findings.append(Finding("$", str(e), "invalid"))
    return (None, sorted(set(findings))) if findings else (mapping, [])


def _conformance_findings(block: Any) -> list[Finding]:
    """Each key of a profile's `conformance` block that its format refuses, by path."""
    try:
        Conformance.model_validate_json(canonical(block))
    except ValidationError as e:
        return _validation_findings(e, block, "$.conformance")
    except ValueError:
        # A number JSON has no spelling for: the profile's own refusal names the block.
        pass
    return []


def check_profile(raw: bytes) -> tuple[Profile | None, list[Finding]]:
    """The service profile `raw` holds and every key of it that the profile format, its
    reader or the credential rule refuses, by path: the profile when there is none,
    None when there is one. The profile is read as `--check` reads it, and no file it
    names is opened."""
    if len(raw) > PROFILE_BYTES:
        return None, [Finding("$", f"a profile holds at most {PROFILE_BYTES:,} bytes", "too_large")]
    document, findings = _document(raw, _reader_values)
    if document is None:
        return None, findings
    readers = service_backend.READERS
    profile = None
    try:
        profile = parse_profile(raw)
        if profile.reader not in readers:
            runs = ", ".join(sorted(readers))
            findings.append(Finding("$.reader", f"this worker runs the readers {runs}", "invalid"))
        else:
            # A reader class checks its own keys when it is built, and opens nothing.
            readers[profile.reader](profile)
    except ProfileRefused as e:
        block = _conformance_findings(document["conformance"]) if e.where == "$.conformance" else []
        findings += block or [Finding(e.where, str(e), "invalid")]
    except WrittenTwice as e:
        findings.append(_written_twice(e))
    except ValidationError as e:
        # The reader's keys sit at the profile's top level.
        findings += _validation_findings(e, document)
    except ValueError as e:
        # A rule of the reader over more than one key.
        findings.append(Finding("$", str(e), "invalid"))
    except RecursionError:
        findings.append(_TOO_DEEP)
    return (None, sorted(set(findings))) if findings else (profile, [])


def read(path: Path, maximum: int) -> bytes:
    """The bytes of the regular file at `path`. One over `maximum` bytes is read as its
    first `maximum + 1`, which its check refuses by size before parsing anything."""
    try:
        return read_file(path, maximum)
    except OSError:
        if not path.is_file() or path.stat().st_size <= maximum:
            raise
    with path.open("rb") as source:
        return source.read(maximum + 1)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `spec-check` on the entry point's subcommands."""
    parser = sub.add_parser(
        "spec-check",
        help="check a read mapping, a service profile or both offline",
        description=_DESCRIPTION,
    )
    parser.add_argument("mapping", type=Path, nargs="?", metavar="MAPPING", help="a read mapping")
    parser.add_argument("--profile", type=Path, metavar="FILE", help="a service profile")
    parser.set_defaults(run=run)


def _mapping_digest(raw: bytes) -> tuple[str | None, list[Finding]]:
    mapping, findings = check_mapping(raw)
    return (None if mapping is None else digest(mapping)), findings


def _profile_digest(raw: bytes) -> tuple[str | None, list[Finding]]:
    profile, findings = check_profile(raw)
    return (None if profile is None else profile.digest), findings


# Each file the command checks: its argument, its size bound, and its check, which
# answers the file's digest, or None and its findings.
_Check = tuple[Path, int, Callable[[bytes], tuple[str | None, list[Finding]]]]


def run(args: argparse.Namespace) -> int:
    checks: list[_Check] = []
    if args.mapping is not None:
        checks.append((args.mapping, MAX_SPEC_BYTES, _mapping_digest))
    if args.profile is not None:
        checks.append((args.profile, PROFILE_BYTES, _profile_digest))
    if not checks:
        print(f"{PROG}: error: name a MAPPING, a --profile FILE or both", file=sys.stderr)
        return 2
    passed: list[str] = []
    found: list[str] = []
    for path, maximum, check in checks:
        try:
            raw = read(path, maximum)
        except OSError:
            print(f"{PROG}: error: {path} cannot be read", file=sys.stderr)
            return 2
        spec_digest, findings = check(raw)
        if spec_digest is not None:
            passed.append(f"ok {spec_digest}  {path}")
        found += [f"{path}: {finding.line()}" for finding in findings]
    # A digest is printed only when every file passes.
    print("\n".join(found or passed))
    return 1 if found else 0
