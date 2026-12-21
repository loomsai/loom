"""The input fields of an op that carry a credential, read one way by the tests that keep
a credential off MCP, out of an example and out of an audit row. A field carries one when
it is marked `CREDENTIAL`, or when its wire name reads as a credential (the rule that
masks one in an example, `server.observability.audit.is_credential` over the name's
words) on a type that is no Literal or Enum."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, get_args

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from server.observability.audit import is_vocabulary
from server.transport.arg_feedback import _marks_credential


def models_in(annotation: Any) -> Iterator[type[BaseModel]]:
    """The models `annotation` holds: itself, or inside a list, tuple, dict value, Optional
    or union, at any depth."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
        return
    for arg in get_args(annotation):
        yield from models_in(arg)


def input_fields(
    model: type[BaseModel], prefix: str = "", above: frozenset[type[BaseModel]] = frozenset()
) -> Iterator[tuple[str, FieldInfo]]:
    """(dotted wire path, field) for every field of `model` and of each nested model it
    holds; a model already on the path is not walked again."""
    above = above | {model}
    for name, info in model.model_fields.items():
        path = f"{prefix}{info.alias or name}"
        yield path, info
        for sub in models_in(info.annotation):
            if sub not in above:
                yield from input_fields(sub, f"{path}.", above)


def marked(info: FieldInfo) -> bool:
    extra = info.json_schema_extra
    return isinstance(extra, dict) and extra.get("x-loom-credential") is True


def reads_as_credential(path: str, info: FieldInfo) -> bool:
    return _marks_credential(path.rsplit(".", 1)[-1]) and not is_vocabulary(info.annotation)


def credential_fields(model: type[BaseModel]) -> list[str]:
    """The dotted wire path of each field of `model`, at any depth, that carries a
    credential: marked, or named as one."""
    return [
        path
        for path, info in input_fields(model)
        if marked(info) or reads_as_credential(path, info)
    ]
