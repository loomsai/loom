"""The bound on the errors the validation of one op input builds.

A list of an op input whose items can be refused states a maximum length or
`Field(fail_fast=True)`, which stops it at its first invalid item; an object of typed
keys or values, a set, a frozenset and a variable tuple always state
`Field(fail_fast=True)`, since each checks its maximum as its items validate. A nested
object that takes no unknown key is a `ClosedModel`.
`tests/unit/test_op_input_error_bound.py` computes, from the declarations, the most
errors each op's input can build and holds it at `ERRORS_BUILT_MAX`.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic_core import PydanticCustomError

ERRORS_BUILT_MAX = 20_000  # not a setting: the most errors one op input may build
UNKNOWN_KEYS_NAMED = 20  # not a setting: as many as a refusal lists


class ClosedModel(BaseModel):
    """An object that takes no unknown key. One that holds more keys than its fields
    and `UNKNOWN_KEYS_NAMED` is refused with one `too_many_keys` error at its own path;
    with that many keys or fewer, each unknown key is named."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _refuse_too_many_keys(cls, value: Any) -> Any:
        if isinstance(value, dict) and len(value) > len(cls.model_fields) + UNKNOWN_KEYS_NAMED:
            raise PydanticCustomError(
                "too_many_keys",
                "Object should have at most {max_keys} keys, not {keys}",
                {"max_keys": len(cls.model_fields), "keys": len(value)},
            )
        return value
