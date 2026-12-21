"""`knowledge.catalog`'s wire contract: every field path of its input and its answer, with
its type, whether it is required and the values an enum takes, pinned in
`snapshots/knowledge_catalog_contract.json`. A changed field, type or value set fails
here, so the change is made on purpose and named in its commit message.

    LOOM_UPDATE_CATALOG_SNAPSHOT=1 .venv/bin/python -m pytest tests/unit/test_catalog_contract.py
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, get_args

from server.core.read_envelope import SourceState
from server.knowledge.api.models_catalog import (
    CATALOG_FIELDS,
    KnowledgeCatalogInput,
    KnowledgeCatalogOutput,
)

SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "knowledge_catalog_contract.json"
Flat = dict[str, dict[str, Any]]


def _ref(schema: Mapping[str, Any]) -> str | None:
    ref = schema.get("$ref")
    return ref.rsplit("/", 1)[-1] if isinstance(ref, str) else None


def _type(schema: Mapping[str, Any]) -> str:
    """A node's type in words: a model by its name, a union of its options' types."""
    if (name := _ref(schema)) is not None:
        return name
    if "anyOf" in schema:
        return " | ".join(sorted({_type(option) for option in schema["anyOf"]}))
    if "const" in schema:
        return "const"
    kind = schema.get("type", "any")
    if kind == "array":
        return f"array<{_type(schema.get('items', {}))}>"
    if kind == "object" and isinstance(schema.get("additionalProperties"), dict):
        return f"map<{_type(schema['additionalProperties'])}>"
    return str(kind)


def _enum(schema: Mapping[str, Any]) -> list[Any]:
    values = list(schema.get("enum", ()))
    if "const" in schema:
        values.append(schema["const"])
    for option in schema.get("anyOf", ()):
        values += _enum(option)
    return values


def _walk(
    schema: Mapping[str, Any],
    defs: Mapping[str, Any],
    path: str,
    required: bool,
    out: Flat,
    seen: frozenset[str],
) -> None:
    """Each path of `schema` into `out`: `.name` a property, `[]` an item, `{}` a value."""
    if path:
        entry: dict[str, Any] = {"type": _type(schema), "required": required}
        if values := _enum(schema):
            entry["enum"] = sorted(values, key=json.dumps)
        out[path] = entry
    for option in [schema, *schema.get("anyOf", ())]:
        name = _ref(option)
        if name is not None and name not in seen:
            _walk_model(defs[name], defs, path, out, seen | {name})
        elif option.get("type") == "array" and option.get("items"):
            _walk(option["items"], defs, f"{path}[]", True, out, seen)
        elif isinstance(option.get("additionalProperties"), dict):
            _walk(option["additionalProperties"], defs, f"{path}{{}}", True, out, seen)
        elif option is not schema and "properties" in option:
            _walk_model(option, defs, path, out, seen)


def _walk_model(
    schema: Mapping[str, Any], defs: Mapping[str, Any], path: str, out: Flat, seen: frozenset[str]
) -> None:
    held = set(schema.get("required", ()))
    for name, field in schema.get("properties", {}).items():
        _walk(field, defs, f"{path}.{name}" if path else name, name in held, out, seen)


def _flat(schema: Mapping[str, Any]) -> Flat:
    out: Flat = {}
    _walk_model(schema, schema.get("$defs", {}), "", out, frozenset())
    return dict(sorted(out.items()))


def _contract() -> dict[str, Flat]:
    """Both models' fields as they validate: a card's serializer, which leaves
    `continued` out when false, hides its fields from a serialization schema."""
    return {
        "input": _flat(KnowledgeCatalogInput.model_json_schema(mode="validation")),
        "output": _flat(KnowledgeCatalogOutput.model_json_schema(mode="validation")),
    }


def test_the_catalogue_contract_is_pinned() -> None:
    contract = _contract()
    if os.environ.get("LOOM_UPDATE_CATALOG_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(contract, indent=2) + "\n", encoding="utf-8")
    assert json.loads(SNAPSHOT.read_text(encoding="utf-8")) == contract, (
        "knowledge.catalog's wire contract changed: if on purpose, run "
        "LOOM_UPDATE_CATALOG_SNAPSHOT=1 .venv/bin/python -m pytest "
        "tests/unit/test_catalog_contract.py and name the change in the commit message"
    )


def test_the_contract_holds_every_card_part_and_card_state() -> None:
    contract = _contract()
    assert contract["input"]["fields[]"]["enum"] == sorted(CATALOG_FIELDS)
    assert len(CATALOG_FIELDS) == 14
    assert contract["output"]["sources[].state"]["enum"] == sorted(get_args(SourceState))
    for path in ("cursor", "reply_chars", "namespace", "org"):
        assert path in contract["input"], path
    for path in (
        "next.arguments",
        "pushed_sets[].tag",
        "repository_sets[].type",
        "summary[]",
        "sources[].pending_notice[].age_s",
        "sources[].continued",
        "set_changed",
        "cut.next.op",
    ):
        assert path in contract["output"], path
    assert contract["input"]["namespace"]["required"] is True
    assert contract["input"]["cursor"] == {"type": "null | string", "required": False}
