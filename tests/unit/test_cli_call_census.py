"""Every input field of every op can be written as a `loom call` token, and the body the
token builds holds a value of the type the op's input model takes. The help of
`loom call <op>` names every field, and asks the server for a section its docs hold.
CH-free."""

from __future__ import annotations

from typing import Any

from loom import cli, cli_fields
from loom.cli_fields import FieldForm, build_body, forms
from pydantic import BaseModel, ValidationError

from server.core.paths import DOCS_DIR
from server.help.app import docs
from server.help.domain import index
from server.operations.arguments import IDENTITY_KEYS
from server.operations.registry import ALL_OPERATIONS

# The pydantic error types, beside those that end in `_type`, that say a value has a type
# the field does not take.
_WRONG_TYPE = frozenset({"int_parsing", "float_parsing", "bool_parsing", "int_from_float"})


def _token(form: FieldForm) -> str:
    """One sample token for a field, written the way its form asks."""
    if form.form == "json":
        return f"{form.field}:={'[]' if form.type.startswith('list[') else '{}'}"
    samples = {"int": "1", "float": "1.5", "bool": "true"}
    return f"{form.field}={samples.get(form.form) or (form.choices[0] if form.choices else 'x')}"


def _wrong_types(model: type[BaseModel], body: dict[str, Any], field: str) -> list[str]:
    """The error types that say `body[field]` has a type `model` does not take, with the
    body validated as the HTTP transport validates it. A missing field, a refused value and
    a model validator's error say nothing about the type. A union reports one error per
    member, so its type is refused only when no member took it: a member that took the
    type and refused the value reports an error of another kind."""
    try:
        model.model_validate(body)
    except ValidationError as e:
        kinds = [err["type"] for err in e.errors() if err["loc"] and err["loc"][0] == field]
        if all(kind.endswith("_type") or kind in _WRONG_TYPE for kind in kinds):
            return kinds
    return []


def test_every_input_field_of_every_op_has_a_form() -> None:
    """Fails when the op table the SDK ships lacks a field an op takes, or holds one it
    does not, so a token for it would be refused or sent to no field."""
    differ = {
        op.name: sorted(fields ^ {f.field for f in forms(op.name)})
        for op in ALL_OPERATIONS
        if (fields := set(op.input_model.model_json_schema().get("properties", {})))
        != {f.field for f in forms(op.name)}
    }
    assert not differ, differ


def test_a_sample_token_of_every_field_has_the_type_the_op_takes() -> None:
    """Fails when the rule that maps a field's hint to its form sends a type the op's
    input model refuses: text for a strict number, a number for text, an element for a
    list."""
    failures = []
    for op in ALL_OPERATIONS:
        for form in forms(op.name):
            token = _token(form)
            wrong = _wrong_types(op.input_model, build_body(op.name, [token]), form.field)
            failures += [f"{op.name}.{form.field}: {token} -> {kind}" for kind in wrong]
    assert not failures, "\n".join(failures)


def test_the_check_fails_on_text_sent_for_a_strict_number() -> None:
    """Fails when the census stops seeing the defect it exists for: text where the op
    takes only a number, or a type no member of a union takes."""
    models = {o.name: o.input_model for o in ALL_OPERATIONS}
    profiles = models["knowledge.source.worker_profiles"]
    assert _wrong_types(profiles, {"limit": "5"}, "limit") == ["int_type"]
    assert _wrong_types(profiles, {"limit": 5}, "limit") == []
    # `pattern` is text or a list of texts: a number is neither, and a text the op refuses
    # for its length is still a type it takes.
    grep = models["code.grep"]
    assert _wrong_types(grep, {"pattern": 5}, "pattern") == ["string_type", "list_type"]
    assert _wrong_types(grep, {"pattern": ""}, "pattern") == []


def test_the_keys_any_op_takes_hold_the_identity_tuple() -> None:
    """Fails when the SDK stamps an identity key on every call that `loom call` would
    refuse as an unknown field."""
    assert set(cli_fields.ANY_OP_KEYS) >= IDENTITY_KEYS


def test_the_offline_help_names_every_field_of_every_op() -> None:
    """Fails when the table `loom call <op> --help` prints without a server leaves out a
    field the op takes, or starts a field's line with anything but its name."""
    missing = {}
    for op in ALL_OPERATIONS:
        named = {line.split()[0] for line in cli._offline_help(op.name).splitlines()[2:] if line}
        if lacks := set(op.input_model.model_json_schema().get("properties", {})) - named:
            missing[op.name] = sorted(lacks)
    assert not missing, missing


def test_the_help_reference_of_every_op_is_a_section_the_server_serves() -> None:
    """Fails when `loom call <op> --help` asks `help.get` for a page or an anchor that
    holds no section for the op: an op with one dot, with two, or with an underscore in
    its group."""
    pages = [page for page in docs.pages(DOCS_DIR) if page[0].startswith("reference/operations/")]
    served = index.build(pages)
    wrong = []
    for op in ALL_OPERATIONS:
        path, anchor = cli._reference(op.name)
        section = index.section_text(served, path, (), anchor)
        heading = f"`{op.name}`"
        if (
            anchor != index.slug(heading)
            or section is None
            or not section.text.startswith(f"## {heading}")
        ):
            wrong.append(op.name)
    assert not wrong, wrong
    assert {"memory.search", "knowledge.source.sync_now", "memory_schema.list"} <= {
        op.name for op in ALL_OPERATIONS
    }
