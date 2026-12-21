"""A call with a wrong argument says how to make it right.

A bare MCP `-32602 "Input validation failed"` with the field errors in
`error.data` does not help: Claude Code never shows `error.data` to the
model, which then reads Loom's source or guesses field names for a few turns.

`feedback(op, arguments, errors)` is the one compact block the error message
carries instead: each field error (loc, type, msg), every unknown key with the
field it most likely meant (nested models too: `target.memory_keys` →
`target.keys`), the op's required and optional args, and one example call —
an argument template for missing fields or a validated correction for
misspelled keys. The example shows `…` in place of the value of an argument
whose name marks a credential (`masked`), as the caller wrote the name and as the
example corrects it, and the line after such an example says so
(`HIDDEN_VALUE_LINE`). It shows a repository reference as the op reads it, without the
user info of a URL. The value of a field an op declares with `EXAMPLE_HIDDEN` reads `…`
too, and the same line follows the example.
"""

from __future__ import annotations

import json
import re
import types
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError

from server.code.domain.index.remote import READ_REFERENCE, without_user_info
from server.core.errors import ValidationError as LoomValidationError
from server.core.hashing import valid_unicode
from server.core.invisible_chars import strip_invisible
from server.core.listed_names import names_fit, quoted_name
from server.observability.audit import is_credential, is_vocabulary
from server.operations.arguments import IDENTITY_KEYS, TRANSPORT_KEYS, known_fields
from server.operations.base import EXAMPLE_HIDDEN
from server.transport.arg_check import asks_namespace, did_you_mean, unknown_args

_MAX_ERRORS = 4
_MAX_OPTIONAL = 14
_MAX_EXAMPLE_CHARS = 320
# The line after an example that hides a value the caller sent. A missing argument reads
# `…` too and the error lines name it, so this line tells the two apart for the retry.
HIDDEN_VALUE_LINE = (
    'A "…" where you sent a value hides that value: send your own value there again.'
)


def _hidden(info: Any) -> bool:
    extra = info.json_schema_extra
    return isinstance(extra, dict) and bool(extra.get("x-mcp-hidden"))


def filled_identity_keys(op: Any) -> frozenset[str]:
    """The identity keys MCP fills for `op`, so never names: all but the `namespace` it
    asks for (`asks_namespace`, the rule its listed schema keeps too)."""
    return IDENTITY_KEYS - {"namespace"} if asks_namespace(op.name) else IDENTITY_KEYS


def _args(op: Any, *, required: bool) -> list[str]:
    filled = filled_identity_keys(op)
    return [
        n
        for n, f in op.input_model.model_fields.items()
        if f.is_required() == required and n not in filled and not _hidden(f)
    ]


def required_args(op: Any) -> list[str]:
    return _args(op, required=True)


def optional_args(op: Any) -> list[str]:
    return _args(op, required=False)


def _model_from_annotation(ann: Any) -> type[BaseModel] | None:
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        return ann
    origin = get_origin(ann)
    if origin is Annotated:
        return _model_from_annotation(get_args(ann)[0])
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in get_args(ann) if arg is not type(None)]
        if len(non_none) == 1:
            return _model_from_annotation(non_none[0])
    return None


def _nested_model(
    model: type[BaseModel], field: str, *, unwrap_optional: bool = False
) -> type[BaseModel] | None:
    info = model.model_fields.get(field)
    ann = getattr(info, "annotation", None)
    if unwrap_optional:
        return _model_from_annotation(ann)
    return ann if isinstance(ann, type) and issubclass(ann, BaseModel) else None


def shaped(model: type[BaseModel], field: str) -> str:
    """`field`, with a nested model's own args in braces
    (`target{keys|filter|search}`), so a help row names the nested shape
    instead of leaving the caller to find it in Loom's source."""
    sub = _nested_model(model, field)
    if sub is None:
        return field
    inner = [n for n, f in sub.model_fields.items() if not _hidden(f)]
    return f"{field}{{{'|'.join(inner)}}}" if inner else field


def _unknown_nested_keys(model: type[BaseModel], value: dict[str, Any]) -> list[str]:
    known = known_fields(model, include_forbidden=True)
    if known is None:
        return []
    return sorted(k for k in value if isinstance(k, str) and k not in known)


def _walk_guesses(
    model: type[BaseModel],
    arguments: dict[str, Any],
    prefix: str,
    out: dict[str, str | None],
    seen: frozenset[type[BaseModel]],
) -> None:
    keys = unknown_args(model, arguments) if not prefix else _unknown_nested_keys(model, arguments)
    # A level's unknown keys are named whole or not at all: the top level's passed the
    # refusal before validation, so this leaves out a nested object's.
    if not names_fit(f"{prefix}{k}" for k in keys):
        keys = []
    near = did_you_mean(model, keys)
    out.update({f"{prefix}{k}": (f"{prefix}{near[k]}" if k in near else None) for k in keys})
    for field, value in arguments.items():
        if not isinstance(field, str) or not isinstance(value, dict):
            continue
        sub = _nested_model(model, field, unwrap_optional=True)
        if sub is None or sub in seen:
            continue
        _walk_guesses(sub, value, f"{prefix}{field}.", out, seen | {sub})


def guesses(model: type[BaseModel], arguments: Any) -> dict[str, str | None]:
    """`{unknown key path: field it meant or None}` at the top level and into
    each nested-model argument."""
    out: dict[str, str | None] = {}
    if not isinstance(arguments, dict):
        return out
    _walk_guesses(model, arguments, "", out, frozenset({model}))
    return out


def _placeholder(model: type[BaseModel], field: str) -> Any:
    ann = str(getattr(model.model_fields[field], "annotation", ""))
    if _nested_model(model, field) is not None:
        return {}
    if "list" in ann:
        return ["…"]
    if "int" in ann or "float" in ann:
        return 1
    if "bool" in ann:
        return True
    return "…"


def _renamed(
    value: dict[str, Any], near: dict[str, str | None], prefix: str
) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    for key, item in value.items():
        name = key
        address = f"{prefix}{key}"
        if address in near:
            target = near[address]
            if target is None:
                return None
            scope, _, name = target.rpartition(".")
            if scope != prefix.removesuffix("."):
                return None
        if name in out:
            return None
        out[name] = item
    return out


def _rename_nested(
    model: type[BaseModel],
    value: dict[str, Any],
    near: dict[str, str | None],
    prefix: str,
    seen: frozenset[type[BaseModel]],
) -> dict[str, Any] | None:
    renamed = _renamed(value, near, prefix)
    if renamed is None:
        return None
    for field, item in list(renamed.items()):
        if not isinstance(field, str) or not isinstance(item, dict):
            continue
        sub = _nested_model(model, field, unwrap_optional=True)
        if sub is None or sub in seen:
            continue
        child = _rename_nested(sub, item, near, f"{prefix}{field}.", seen | {sub})
        if child is None:
            return None
        renamed[field] = child
    return renamed


def example(
    op: Any,
    arguments: dict[str, Any],
    near: dict[str, str | None],
    *,
    fill_missing: bool = True,
) -> dict[str, Any] | None:
    """Keep supplied values while correcting names and filling missing slots."""
    model = op.input_model
    skip = filled_identity_keys(op) | TRANSPORT_KEYS
    if any(target in skip for target in near.values()):
        return None
    call = _rename_nested(
        model,
        {k: v for k, v in arguments.items() if k not in skip},
        near,
        "",
        frozenset({model}),
    )
    if call is None:
        return None
    if fill_missing:
        for field in required_args(op):
            call.setdefault(field, _placeholder(model, field))
    return call


class TooLongToShow(Exception):
    """A call holds more members, or more characters of the strings an example keeps, than
    an example has characters, or a name longer than one."""


# The name rule reads a field name in lower snake case; an object with no model holds
# the caller's own spelling. Each pattern is one reading of where the words of a name
# break, and a name marks a credential when any reading does. All three break at a
# character that is no ASCII letter or digit (`client-secret`, `X-Api-Key`). The first
# also breaks at a capital after a lower-case letter or a digit and at the last capital
# of a run before a lower-case letter (`apiKey`, `DBPassword`); the second keeps a run
# of capitals whole before a lower-case word (`APIkey`, `DBpassword`); the third breaks
# at no capital (`passWord`, `PASSword`).
_WORD_BREAKS = (
    re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[^A-Za-z0-9]+"),
    re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z][A-Z])(?=[a-z])|[^A-Za-z0-9]+"),
    re.compile(r"[^A-Za-z0-9]+"),
)


def _marks_credential(key: str) -> bool:
    return any(is_credential(breaks.sub("_", key).lower()) for breaks in _WORD_BREAKS)


def _item_annotation(annotation: Any) -> Any:
    """The annotation of a list field's items, through `Annotated` and a union with None;
    None for a field that is no list."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _item_annotation(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _item_annotation(non_none[0]) if len(non_none) == 1 else None
    return get_args(annotation)[0] if origin is list and get_args(annotation) else None


def _as_read(info: Any, items: Any, shown: Any) -> Any:
    """`shown`, the value under a field an op declares with `info`, with a repository
    reference as the op reads it (`without_user_info`): a string under a field whose
    metadata holds `READ_REFERENCE`, and each string of a list whose items, declared
    `items`, hold it. Any other value is returned as it is."""
    if isinstance(shown, str) and any(m is READ_REFERENCE for m in info.metadata):
        return without_user_info(shown)
    if (
        isinstance(shown, list)
        and get_origin(items) is Annotated
        and any(m is READ_REFERENCE for m in get_args(items)[1:])
    ):
        return [without_user_info(item) if isinstance(item, str) else item for item in shown]
    return shown


def masked(model: type[BaseModel] | None, value: Any, *, as_sent: bool = False) -> Any:
    """`value` as an example shows it: in every object, at any depth, `…` in place of a
    non-empty string, array or object under a name that marks a credential
    (`audit.is_credential`, on each reading of the name in lower snake case,
    `_WORD_BREAKS`). A field `model` declares as a Literal or Enum keeps its value, which
    names a mode; an object in an array is read with no model. A missing array argument
    under such a name reads the plain `…`, not the one-item array that is its template.
    A repository reference is shown as the op reads it, without the user info of a URL
    (`_as_read`): under a field of `model`, of a model nested in it, or of the model a
    list's items are declared with. In those places a non-empty string, array or object
    under a field declared with `EXAMPLE_HIDDEN` reads `…`. `value` and what it holds are
    not changed.

    Raises `TooLongToShow` once the members of the objects and arrays read and the
    characters of the strings kept are together more than an example has characters, or
    at a name longer than an example. A member and a character of a kept string are each
    at least one character of the text and a name is in it whole, so no example shows
    that call, and the rest of it is not read. With `as_sent`, `value` is the arguments
    as sent, read before a correction renames a key: a string kept there can still be
    hidden under its corrected name, so only members and names are counted. Those are
    counted to bound the read: a call past the room there gets no example, even when its
    correction would hide the members or rename the key. A reference is counted as sent
    and read after that, so the rule reads no string longer than an example; with
    `as_sent`, where no string is counted, none is read."""
    room = _MAX_EXAMPLE_CHARS
    counted = (dict, list) if as_sent else (dict, list, str)

    def walk(model: type[BaseModel] | None, value: Any, item: type[BaseModel] | None) -> Any:
        """`item` is the model an array's objects are declared with: it names their
        references and their `EXAMPLE_HIDDEN` fields, and keeps no value a name alone
        would hide."""
        nonlocal room
        if isinstance(value, counted):
            room -= len(value)
            if room < 0:
                raise TooLongToShow
        if not isinstance(value, dict | list):
            return value
        if isinstance(value, list):
            return [walk(None, member, item) for member in value]
        fields = model.model_fields if model is not None else {}
        declared = fields if model is not None or item is None else item.model_fields
        out: dict[Any, Any] = {}
        for key, member in value.items():
            if isinstance(key, str) and len(key) > _MAX_EXAMPLE_CHARS:
                raise TooLongToShow
            info = fields.get(key) if isinstance(key, str) else None
            annotation = info.annotation if info is not None else None
            if (
                isinstance(key, str)
                and _marks_credential(key)
                and member
                and isinstance(member, str | list | dict)
                and not is_vocabulary(annotation)
            ):
                out[key] = "…"
                continue
            typed = declared.get(key) if isinstance(key, str) else None
            if (
                typed is not None
                and member
                and isinstance(member, str | list | dict)
                and any(m is EXAMPLE_HIDDEN for m in typed.metadata)
            ):
                out[key] = "…"
                continue
            of = _item_annotation(typed.annotation) if typed is not None else None
            below = _model_from_annotation(typed.annotation) if typed is not None else None
            shown = walk(
                _model_from_annotation(annotation), member, below or _model_from_annotation(of)
            )
            out[key] = shown if as_sent or typed is None else _as_read(typed, of, shown)
        return out

    return walk(model, value, None)


def _hides(told: Any, sent: Any) -> bool:
    """Whether `told`, a value as an example shows it, reads `…` where the call holds
    another value, at any depth. A value the reads returned as it is hides nothing (a
    NaN is shown as sent and is not equal to itself), and neither does a repository
    reference shown as the op reads it."""
    if told is sent:
        return False
    if isinstance(told, dict) and isinstance(sent, dict):
        return any(_hides(item, sent[key]) for key, item in told.items() if key in sent)
    if isinstance(told, list) and isinstance(sent, list):
        return any(map(_hides, told, sent))
    return bool(told == "…" and sent != "…")


def _retry_example(
    op: Any,
    arguments: Any,
    near: dict[str, str | None],
    errors: list[dict[str, Any]],
) -> tuple[dict[str, Any], str, bool] | None:
    """The example call as shown, its text, and whether the example hides a value the
    caller sent: the `…` that fills a missing argument hides none."""
    if not isinstance(arguments, dict):
        return None
    has_correction = any(near.values())
    if not has_correction:
        fillable = {(field,) for field in required_args(op)}
        if not errors or any(
            error.get("type") != "missing" or tuple(error.get("loc") or ()) not in fillable
            for error in errors
        ):
            return None
    call = example(op, arguments, near, fill_missing=not has_correction)
    if call is None:
        return None
    model = op.input_model
    # A value is hidden under the name as sent and under the name a correction gives its
    # key. The first pass reads the arguments an example keeps and no others, so its
    # copy renames to an object whenever `call` is one.
    unshown = filled_identity_keys(op) | TRANSPORT_KEYS
    kept = {k: v for k, v in arguments.items() if k not in unshown}
    try:
        sent = masked(model, kept, as_sent=True)
        told = masked(model, example(op, sent, near, fill_missing=not has_correction))
    except TooLongToShow:
        return None
    shown = json.dumps(told, ensure_ascii=False, default=str)
    if len(shown) > _MAX_EXAMPLE_CHARS or not valid_unicode(shown):
        return None
    if has_correction:
        # The values as sent decide whether the corrected call is valid: the placeholder
        # of a credential is not the value a retry sends.
        identity = {k: v for k, v in arguments.items() if k in IDENTITY_KEYS}
        try:
            model.model_validate({**identity, **call})
        except ValidationError:
            return None
    # A correction fills nothing, so every argument of its example was sent; without one
    # an argument the call did not hold is a filled slot.
    was_sent = call.keys() if has_correction else call.keys() & kept.keys()
    hides = any(_hides(told[key], call[key]) for key in was_sent)
    return told, shown, hides


def _one_line(text: str) -> str:
    """`text` as it is when every character prints and none renders as nothing, else as
    an answer repeats a name (`quoted_name`): quoted with each such character escaped, or
    not shown. A line break in it then makes no line of its own."""
    return text if text.isprintable() and strip_invisible(text) == text else quoted_name(text)


def _error_line(e: dict[str, Any]) -> str:
    loc = e.get("loc") or ()
    path = ".".join(_one_line(p) if isinstance(p, str) else str(p) for p in loc) or "arguments"
    msg = _one_line(str(e.get("msg") or ""))
    return f"{path}: {msg} [{e.get('type') or 'invalid'}]"


def feedback(
    op: Any,
    arguments: Any,
    errors: list[dict[str, Any]],
    *,
    left_out: int = 0,
    include_example: bool = True,
) -> tuple[str, dict[str, Any]]:
    """`(message, data)` for a call whose arguments failed validation: the
    message is the whole correction in one line-per-part block; `data`
    carries the same parts typed, plus the `errors` the refusal lists
    (`validation_errors`) and, as `errors_more`, the `left_out` count of those it
    does not."""
    model = op.input_model
    near = guesses(model, arguments)
    req, opt = required_args(op), optional_args(op)
    retry = _retry_example(op, arguments, near, errors) if include_example else None
    lines = [f"{op.name}: invalid arguments."]
    lines += [_error_line(e) for e in errors[:_MAX_ERRORS]]
    if len(errors) + left_out > _MAX_ERRORS:
        lines.append(f"(+{len(errors) + left_out - _MAX_ERRORS} more errors)")
    for key, target in near.items():
        meant = f" — did you mean {target!r}?" if target else ""
        lines.append(f"unknown {quoted_name(key)}{meant}")
    lines.append("required: " + (", ".join(req) or "none"))
    if opt:
        more = f" (+{len(opt) - _MAX_OPTIONAL})" if len(opt) > _MAX_OPTIONAL else ""
        lines.append("optional: " + ", ".join(opt[:_MAX_OPTIONAL]) + more)
    data = {
        # HTTP's code for the same request (a 422 `detail.code`).
        "code": LoomValidationError.code,
        "errors": errors,
        "op": op.name,
        "required": req,
        "optional": opt,
        "unknown": near,
    }
    if left_out:
        data["errors_more"] = left_out
    if retry is not None:
        call, shown, hides = retry
        lines.append(f"example: {shown}")
        if hides:
            lines.append(HIDDEN_VALUE_LINE)
        data["example"] = call
    return "\n".join(lines), data


def tool_error(message: str, data: dict[str, Any]) -> dict[str, Any]:
    """The MCP tool result for a call that cannot run as sent: isError, the
    correction as text (what Claude Code shows the model) and the same parts
    as structuredContent. A JSON-RPC error frame reached the model as its
    message alone."""
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
        "structuredContent": data,
    }


def refused_result(op: Any, detail: dict[str, Any]) -> dict[str, Any]:
    """`tool_error` for a refusal made before validation (a write's
    misspelled argument), with the op's args named so the retry needs no
    help call."""
    message = str(detail.get("message") or f"{op.name}: argument refused")
    if detail.get("code") == "UNKNOWN_ARGUMENT":
        req, opt = required_args(op), optional_args(op)
        message += "\nrequired: " + (", ".join(req) or "none")
        if opt:
            message += "\noptional: " + ", ".join(opt[:_MAX_OPTIONAL])
    return tool_error(message, {**detail, "op": op.name})
