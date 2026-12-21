"""A decision's people fields as a read serves them, and the record keys and tags they are
stored as (docs/architecture/decision-lineage.md, Versions and their sources).

A person is a name with its person keys (keyed hashes, never an address) and, for a team,
its group's entity address. A record stores each person as its name in the plain field
(`decision_maker`, `owner`) and as a compact JSON string in its `*_ref` field, since the
record schema's field types are scalars. A decision's memory row carries one people tag per
person key (`people_tags`), which the people read finds decisions by. Pure: no I/O."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from server.memory.domain.decision_schema import BASES, MAKER_TAG, OWNER_TAG
from server.memory.domain.decision_schema import Basis as Basis  # re-exported: a people type
from server.memory.domain.lineage import EXTRACTOR_AGENT

# The people fields of a decision, each with a `<field>_basis` record key.
PEOPLE_FIELDS: Final = ("decision_maker", "owner", "due")
# The decision extractor: a decision maker it stored is no person, and reads as none.
MINING_PROCESS: Final = EXTRACTOR_AGENT
# not a setting: the longest name a ref keeps, as quoted or sent
NAME_CHARS: Final = 200


@dataclass(frozen=True, slots=True)
class PersonRef:
    name: str
    # Person keys when the person was identified by a verified key, else ().
    keys: tuple[str, ...] = ()
    # A group's entity address when the value names a team; '' otherwise.
    group: str = ""


@dataclass(frozen=True, slots=True)
class People:
    decision_maker: PersonRef | None = None
    decision_maker_basis: Basis | None = None
    owner: PersonRef | None = None
    owner_basis: Basis | None = None
    due: date | None = None
    due_basis: Basis | None = None
    due_text: str = ""


def _text(record: Mapping[str, Any], name: str) -> str:
    value = record.get(name)
    return value.strip() if isinstance(value, str) else ""


def _basis(record: Mapping[str, Any], name: str) -> Basis | None:
    value = _text(record, name)
    return next((b for b in BASES if b == value), None)


def _ref(record: Mapping[str, Any], field: str) -> PersonRef | None:
    """The person stored under `field`: its ref when readable, else its name alone."""
    name = _text(record, field)
    try:
        raw = json.loads(_text(record, f"{field}_ref") or "null")
    except ValueError:
        raw = None
    if isinstance(raw, dict) and isinstance(raw.get("name"), str) and raw["name"].strip():
        keys = raw.get("keys")
        group = raw.get("group")
        return PersonRef(
            name=raw["name"].strip()[:NAME_CHARS],
            keys=tuple(k for k in keys if isinstance(k, str) and k)
            if isinstance(keys, list)
            else (),
            group=group if isinstance(group, str) else "",
        )
    return PersonRef(name=name[:NAME_CHARS]) if name else None


def _due(record: Mapping[str, Any]) -> date | None:
    try:
        return date.fromisoformat(_text(record, "due"))
    except ValueError:
        return None


def read_people(record: Mapping[str, Any], *, writer_agent: str) -> People:
    """The people fields a read serves of a stored record. A decision maker equal to the
    extractor reads as none, with no basis; one equal to `writer_agent` with no stored basis
    reads `self`; a stored basis is served as stored. A `*_ref` is parsed from its JSON
    string; an unreadable one reads as the name with no keys."""
    maker = _ref(record, "decision_maker")
    maker_basis = _basis(record, "decision_maker_basis")
    if maker is not None and maker.name == MINING_PROCESS:
        maker, maker_basis = None, None
    elif maker is not None and maker_basis is None and maker.name == writer_agent:
        maker_basis = "self"
    owner = _ref(record, "owner")
    due = _due(record)
    return People(
        decision_maker=maker,
        decision_maker_basis=maker_basis if maker is not None else None,
        owner=owner,
        owner_basis=_basis(record, "owner_basis") if owner is not None else None,
        due=due,
        due_basis=_basis(record, "due_basis") if due is not None else None,
        due_text=_text(record, "due_text") if due is not None else "",
    )


def _ref_json(ref: PersonRef) -> str:
    return json.dumps(
        {"group": ref.group, "keys": list(ref.keys), "name": ref.name[:NAME_CHARS]},
        separators=(",", ":"),
        sort_keys=True,
    )


def to_record(people: People) -> dict[str, Any]:
    """The record keys of `people`: a person as its name and its ref's JSON string, a
    basis as stored, the due date in ISO form; an unset field is None, which a record write
    stores as absent."""
    out: dict[str, Any] = {}
    for field, ref, basis in (
        ("decision_maker", people.decision_maker, people.decision_maker_basis),
        ("owner", people.owner, people.owner_basis),
    ):
        out[field] = ref.name[:NAME_CHARS] if ref is not None else None
        out[f"{field}_ref"] = _ref_json(ref) if ref is not None else None
        out[f"{field}_basis"] = basis if ref is not None else None
    out["due"] = people.due.isoformat() if people.due is not None else None
    out["due_basis"] = people.due_basis if people.due is not None else None
    out["due_text"] = people.due_text if people.due is not None and people.due_text else None
    return out


def people_tags(people: People) -> list[str]:
    """The people tags of a decision's memory row: `decision:owner:<key>` per person key of
    its owner, then `decision:maker:<key>` per person key of its decision maker, each once."""
    tags = [f"{OWNER_TAG}{k}" for k in (people.owner.keys if people.owner else ())]
    tags += [
        f"{MAKER_TAG}{k}" for k in (people.decision_maker.keys if people.decision_maker else ())
    ]
    return list(dict.fromkeys(tags))
