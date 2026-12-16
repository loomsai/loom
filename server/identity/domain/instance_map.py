"""The map file of a consolidation import (`loom instance import --map`, `instance.import`):
parsed and checked with no target state, and the orgs it names; and the version the
transfer ledger gives a deleted transfer, which the ledger store and the erasure step
write. Pure."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from server.core.cell import ORG_FREE, ORG_MAX_BYTES, named_org, org_name_refusal
from server.core.errors import ValidationError
from server.core.hashing import valid_unicode

NsAction = Literal["create", "merge", "skip"]
SubjectAction = Literal["claim", "map", "keep", "drop"]
# The org index rows one import writes, which a consolidation's handful of orgs, each
# key's prefixes counted, stays far below.
MAP_ORGS_MAX = 10_000  # not a setting: a bound on the orgs one map names
# A deleted transfer's version, the largest UInt64, as `instance.transfer.delete` and an
# erasure write it: no later write, made from a read before the delete, replaces it.
DELETED_VERSION = 2**64 - 1


class MapError(ValidationError):
    """The map file is malformed: the message names the entry, and the caller's own
    map is all it quotes."""


@dataclass(frozen=True)
class NsRule:
    action: NsAction
    target: str = ""
    grants: bool = False


@dataclass(frozen=True)
class SubjectRule:
    action: SubjectAction
    target: str = ""


@dataclass
class MapFile:
    orgs: dict[str, str] = field(default_factory=dict)
    namespaces: dict[str, NsRule] = field(default_factory=dict)
    subjects: dict[str, SubjectRule] = field(default_factory=dict)
    sso_same_issuer: bool = False


def quoted(value: object) -> str:
    """A value the caller sent, as a refusal names it: in single quotes, with none inside
    and no line break, so a failed request's log row, which keeps a message's quoted spans
    out (`bounded_error`), never holds it. A map's keys name subjects, often by email."""
    # `splitlines`, as the log row keeps a message's first line by it: YAML escapes give a
    # key \v, \f, U+0085, U+2028 or U+2029 too.
    text = " ".join(str(value).replace("'", '"').splitlines())
    # A lone surrogate (a YAML or JSON escape gives one) as its escape: no UTF-8 holds it.
    return "'" + text.encode("utf-8", "backslashreplace").decode() + "'"


def _flag(where: str, v: Any) -> bool:
    if not isinstance(v, bool):
        raise MapError(f"{where}: expected true or false")
    return v


def _name(where: str, v: Any) -> str:
    if not isinstance(v, str) or not v:
        raise MapError(f"{where}: expected a name")
    return v


def _ns_rule(key: str, raw: Any) -> NsRule:
    at = f"namespaces.{quoted(key)}"
    if raw in ("create", "skip"):
        return NsRule(raw)
    if isinstance(raw, dict):
        if set(raw) - {"rename", "merge", "grants"} or ("rename" in raw) == ("merge" in raw):
            raise MapError(f"{at}: give one of rename or merge (and grants)")
        if "rename" in raw:
            if "grants" in raw:
                raise MapError(f"{at}: grants applies to merge only")
            return NsRule("create", _name(f"{at}.rename", raw["rename"]))
        grants = _flag(f"{at}.grants", raw.get("grants", False))
        return NsRule("merge", _name(f"{at}.merge", raw["merge"]), grants)
    raise MapError(f"{at}: expected create, skip, {{rename: …}} or {{merge: …}}")


def _subject_rule(key: str, raw: Any) -> SubjectRule:
    at = f"subjects.{quoted(key)}"
    if raw in ("claim", "drop", "keep"):
        return SubjectRule(raw)
    if isinstance(raw, dict) and set(raw) == {"claim"}:
        return SubjectRule("claim", _name(f"{at}.claim", raw["claim"]))
    if isinstance(raw, str) and raw:
        return SubjectRule("map", raw)
    raise MapError(f"{at}: expected a target subject, claim, {{claim: …}}, keep or drop")


def _keyed(section: str, raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise MapError(f"{section}: expected a mapping")
    for k in raw:
        if not isinstance(k, str) or k.count("/") < 1 or not k.split("/", 1)[1]:
            raise MapError(f"{section}.{quoted(k)}: keys are <source org>/<name>")
    return raw


def _surrogate_at(rules: MapFile) -> str:
    """The entry of `rules` whose key or target holds a lone surrogate, which a YAML escape
    gives and no plan line, ledger row or response holds ('' for none). Each distinct
    string is encoded once: a YAML alias may name one string in every entry. `orgs` is
    checked by `org_refusal`."""
    seen: set[str] = set()
    for section, entries in (("namespaces", rules.namespaces), ("subjects", rules.subjects)):
        for key, rule in entries.items():
            for text in (key, rule.target):
                if text in seen:
                    continue
                seen.add(text)
                if not valid_unicode(text):
                    return f"{section}.{quoted(key)}"
    return ""


def parse_map(raw: Any) -> MapFile:
    """The map file's YAML, parsed and checked (no target state needed)."""
    if raw is None:
        return MapFile()
    if not isinstance(raw, dict):
        raise MapError("the map file is a mapping with orgs, namespaces and subjects")
    unknown = set(raw) - {"orgs", "namespaces", "subjects", "sso_same_issuer"}
    if unknown:
        # Quoted first: YAML keys may be numbers too, which do not sort with names.
        raise MapError(f"unknown map keys: {', '.join(sorted(map(quoted, unknown)))}")
    orgs = {} if raw.get("orgs") is None else raw["orgs"]
    if not isinstance(orgs, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in orgs.items()
    ):
        raise MapError("orgs: expected <source org>: <target org> pairs")
    for k, v in orgs.items():
        if reason := org_refusal(k) or org_refusal(v):
            raise MapError(f"orgs.{quoted(k)}: names an org no cell may hold: {reason}")
    rules = MapFile(
        orgs=dict(orgs),
        namespaces={
            k: _ns_rule(k, v) for k, v in _keyed("namespaces", raw.get("namespaces")).items()
        },
        subjects={
            k: _subject_rule(k, v) for k, v in _keyed("subjects", raw.get("subjects")).items()
        },
        sso_same_issuer=_flag("sso_same_issuer", raw.get("sso_same_issuer", False)),
    )
    if at := _surrogate_at(rules):  # after the shapes: each a string, not an alias's tree
        raise MapError(f"{at}: holds a lone surrogate, which no name may")
    return rules


def load_map(text: str) -> MapFile:
    """A map file's text, parsed and checked; a MapError names what is wrong and where,
    quoting no more than the entry's key: a YAML error by where the parser stopped and
    where what it was reading starts (an unclosed bracket's own line)."""
    import yaml

    try:
        raw = yaml.safe_load(text) if text else None
    except yaml.YAMLError as e:
        at = [
            f"line {m.line + 1}, column {m.column + 1}"
            for m in (getattr(e, "problem_mark", None), getattr(e, "context_mark", None))
            if m is not None
        ]
        if not at and isinstance(position := getattr(e, "position", None), int):
            at = [f"character {position + 1}"]  # one YAML refuses anywhere: no line
        raise MapError(f"the map is not YAML: {', in what starts at '.join(at)}") from None
    except RecursionError:
        raise MapError("the map is not YAML: it nests deeper than the parser reads") from None
    except ValueError:  # a number past 4300 digits, a date no calendar holds
        raise MapError("the map is not YAML: it holds a number or a date it cannot read") from None
    return parse_map(raw)


def org_refusal(org: str) -> str:
    """Why no cell may hold an org of this name ('' when one may), by the router's rule:
    one that names no tenant, holds what Postgres text cannot (a NUL, or a lone surrogate,
    which a YAML or JSON escape gives), or is longer than `ORG_MAX_BYTES` bytes."""
    if named_org(org) is None:
        return "an org name is empty, '-' or '*', or holds a NUL or a lone surrogate"
    return org_name_refusal(org)


def named_orgs(source_orgs: Iterable[str], rules: MapFile) -> list[str]:
    """Every org an import of `source_orgs` under `rules` names: each source org, each org
    an entry of the map may name, and the target orgs they land in. An org's name may hold
    `/`, so a `<org>/<name>` key names each of its prefixes up to a `/`: more orgs than
    the plan reads, which only lets an erasure in one of them hold the import at its
    queuing until it completes, end the import, or drop the bundle of one that began to
    apply. A prefix that names no tenant (`cell.ORG_FREE`), which no erasure is of, is
    passed over; a key with a prefix no cell may hold otherwise (`org_refusal`), or a map
    naming more than `MAP_ORGS_MAX` orgs, is refused: the set stays small, each name fits
    a query's field, and no org a key may name goes unnamed. It reads up to every
    character of the map: callers run it off the event loop."""
    # Checked where they were read: the bundle's orgs when it opened, the map's by `parse_map`.
    named = {*source_orgs, *rules.orgs, *rules.orgs.values()}
    for section, keys in (("namespaces", rules.namespaces), ("subjects", rules.subjects)):
        for key in keys:
            i = key.find("/")
            while i >= 0 and len(named) <= MAP_ORGS_MAX:
                if i > ORG_MAX_BYTES:  # as many bytes at least: no longer prefix fits
                    raise MapError(
                        f"{section}.{quoted(key)}: names an org longer than {ORG_MAX_BYTES} bytes"
                    )
                if (prefix := key[:i]) not in ORG_FREE:
                    if reason := org_refusal(prefix):
                        raise MapError(
                            f"{section}.{quoted(key)}: names an org no cell may hold: {reason}"
                        )
                    named.add(prefix)
                i = key.find("/", i + 1)
    if len(named) > MAP_ORGS_MAX:
        raise MapError(f"the map names more than {MAP_ORGS_MAX} orgs, counting each key's prefixes")
    return sorted(named)
