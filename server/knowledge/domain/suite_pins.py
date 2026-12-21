"""The evidence pins of a regression suite's cases: what a pin may name, which pins a
publish keeps as stored and which it resolves, and which cases drifted. Pure: the reads
are in server/knowledge/app/suite_pins.py.

A pin names one item of the suite's own namespace: a document by its address, a memory
key the namespace itself holds, or an indexed file by its path. A publish stores each
pin with the item's revision and content digest at that moment. A case drifts when an
item it pins now holds another digest, or no longer exists: its outcomes are then no
evidence until a revision pins the current items.

A pin is a plain dict with the keys of the wire model `SuitePin`, inside a case dict."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.core.errors import ValidationError
from server.knowledge.domain.suites import Case

# What a pin names in its kind: (kind, key, path).
PinRef = tuple[str, str, str]
# A pin that must be read before it is stored: (case_id, its index in the case, its ref).
ToResolve = tuple[str, int, PinRef]
# What a refusal calls the item each kind names, and the field that names it.
_ITEM = {
    "document_revision": ("document", "key"),
    "memory_version": ("memory key", "key"),
    "commit": ("indexed file", "path"),
}


@dataclass(frozen=True, slots=True)
class Current:
    """An item's current revision and content digest, as a pin stores them."""

    revision: str
    digest: str


def ref(pin: Mapping[str, Any]) -> PinRef:
    return str(pin["kind"]), str(pin["key"]), str(pin["path"])


def named_by(kind: str) -> str:
    """The field a pin of `kind` names its item by: `key` or `path`."""
    return _ITEM[kind][1]


def pinned(cases: Iterable[Case]) -> dict[PinRef, dict[str, str]]:
    """Every item the pins of `cases` name, with the digest its pins stored at each
    revision they pinned."""
    out: dict[PinRef, dict[str, str]] = {}
    for case in cases:
        for pin in case.get("pins") or ():
            out.setdefault(ref(pin), {})[str(pin["revision"])] = str(pin["digest"])
    return out


def _refused(case_id: str, message: str, reason: str, field: str) -> ValidationError:
    return ValidationError(
        f"case {case_id!r}: {message}", reason=reason, field=field, case_id=case_id
    )


def check_pins(cases: Sequence[Case], namespace: str) -> None:
    """Refuse a pin no revision may hold, naming the case and the field: one that names
    another namespace (`pin_outside_namespace`), one without the field its kind names it
    by or with the field its kind does not use (`pin_shape`), and one that repeats an
    earlier pin of its case (`pin_repeated`). Reads nothing, so a pin of another
    namespace is refused the same way whatever that namespace holds."""
    for case in cases:
        case_id = str(case["case_id"])
        seen: set[PinRef] = set()
        for i, pin in enumerate(case.get("pins") or ()):
            if pin["namespace"] not in ("", namespace):
                raise _refused(
                    case_id,
                    f"`pins[{i}].namespace` names another namespace; a pin names an item "
                    "of the suite's own namespace",
                    "pin_outside_namespace",
                    f"pins[{i}].namespace",
                )
            kind = pin["kind"]
            field = named_by(kind)
            unused = "key" if field == "path" else "path"
            if not pin[field]:
                raise _refused(
                    case_id,
                    f"`pins[{i}].{field}` is required for kind {kind!r}",
                    "pin_shape",
                    f"pins[{i}].{field}",
                )
            if pin[unused]:
                raise _refused(
                    case_id,
                    f"`pins[{i}].{unused}` is not used by kind {kind!r}",
                    "pin_shape",
                    f"pins[{i}].{unused}",
                )
            if ref(pin) in seen:
                raise _refused(
                    case_id,
                    f"`pins[{i}]` repeats an earlier pin of the case",
                    "pin_repeated",
                    f"pins[{i}]",
                )
            seen.add(ref(pin))


def stored(case: Case) -> Case:
    """The case as a revision stores it: without `pins` when it holds none, so a case
    without pins keeps the text a build without them stores, and with each pin's
    namespace empty, the suite's own, and its pins sorted by what they name, so a file
    that only reorders them is the same document."""
    pins = case.get("pins")
    if not pins:
        return {name: value for name, value in case.items() if name != "pins"}
    return {**case, "pins": sorted(({**pin, "namespace": ""} for pin in pins), key=ref)}


def plan(cases: Sequence[Case], head_cases: Sequence[Case]) -> tuple[list[Case], list[ToResolve]]:
    """The cases with each pin kept as stored where it can be, and the pins to resolve.
    A pin with a revision that equals in kind, key, path and revision a pin of the same
    case in `head_cases` (the revision the publish edits) keeps that stored pin, its
    digest included, with no read: a drifted pin stays drifted until it is pinned again
    with an empty revision. Every other pin is to resolve."""
    held = {
        (str(case["case_id"]), *ref(pin), str(pin["revision"])): pin
        for case in head_cases
        for pin in case.get("pins") or ()
    }
    out: list[Case] = []
    wanted: list[ToResolve] = []
    for case in cases:
        case_id = str(case["case_id"])
        pins: list[dict[str, Any]] = []
        for i, pin in enumerate(case.get("pins") or ()):
            kept = held.get((case_id, *ref(pin), str(pin["revision"]))) if pin["revision"] else None
            if kept is None:
                wanted.append((case_id, i, ref(pin)))
                kept = pin
            pins.append(dict(kept))
        out.append({**case, "pins": pins})
    return out, wanted


def resolved(
    case_id: str, index: int, pin: Mapping[str, Any], current: Current | None
) -> dict[str, Any]:
    """The pin as stored at the item's current revision and digest, or a refusal: the
    namespace holds no such item (`pin_not_found`), or the pin asks for a revision that
    is not the current one (`pin_not_current`)."""
    noun, field = _ITEM[str(pin["kind"])]
    if current is None:
        raise _refused(
            case_id,
            f"`pins[{index}].{field}` names no {noun} of this namespace",
            "pin_not_found",
            f"pins[{index}].{field}",
        )
    asked = str(pin["revision"])
    if asked and asked != current.revision:
        raise _refused(
            case_id,
            f"`pins[{index}].revision` {asked!r} is not the current revision "
            f"{current.revision!r}; send it empty to pin the current one",
            "pin_not_current",
            f"pins[{index}].revision",
        )
    return {**pin, "revision": current.revision, "digest": current.digest}


def drifted(cases: Iterable[Case], current: Mapping[PinRef, Current]) -> list[str]:
    """The ids of the cases with a pin whose item is gone or now holds another digest
    than the stored one, sorted."""
    return sorted(
        str(case["case_id"])
        for case in cases
        if any(
            (now := current.get(ref(pin))) is None or now.digest != pin["digest"]
            for pin in case.get("pins") or ()
        )
    )
