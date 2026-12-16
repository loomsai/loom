"""The YAML settings file: `version: 1` and a flat `settings:` mapping of field
names (the `LOOM_<FIELD>` names, lowercase) to values.

Read only when LOOM_SETTINGS_FILE names it. It ranks below the dotenv file and the
environment, above the defaults. A secret, a key given twice, an unsupported
version or a value of the wrong type or outside its bounds refuses to start, also
when the environment or the dotenv file sets that setting too. A name no setting has is
logged and ignored, as an unknown `LOOM_*` variable is: builds N-1 and N share one
file during a rolling upgrade. Secrets stay in the environment or a secrets
manager, never in a file that is committed. `schemas/loom-settings.schema.json`
describes the file for editors, which catches a misspelt name there.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Hashable
from typing import Any

from pydantic import ValidationError
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from server.core.env_file import settings_file_path
from server.settings._env import is_secret_field
from server.settings._live import coerce

log = logging.getLogger(__name__)

VERSIONS = (1,)


class SettingsFileError(ValueError):
    """The settings file cannot be used; the message names the file and the key."""


# `<<` (a merge) and `=` (the value key) are rewritten by the flatten itself.
_YAML_MERGE = "tag:yaml.org,2002:merge"
_YAML_VALUE = "tag:yaml.org,2002:value"
_YAML_SPECIAL_KEYS = frozenset({_YAML_MERGE, _YAML_VALUE})


def _load_yaml(f: Any) -> Any:
    """`yaml.safe_load`, refusing a key given twice in one mapping, which the plain
    loader settles silently by keeping the last."""
    import yaml

    class _Strict(yaml.SafeLoader):
        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._checked: set[yaml.Node] = set()

        # Own keys are checked before a `<<:` merge rewrites the node in place.
        def flatten_mapping(self, node: yaml.MappingNode) -> None:
            if node not in self._checked:
                self._checked.add(node)
                _own_keys_once(self, node)
            _merge(self, node)

    # The merge-key spec's order: own keys win, then the first source of `<<: [...]`.
    # The pairs go lowest first, since the constructor keeps the last of a key.
    def _merge(loader: _Strict, node: yaml.MappingNode) -> None:
        merged: list[tuple[yaml.Node, yaml.Node]] = []
        own: list[tuple[yaml.Node, yaml.Node]] = []
        for key_node, value_node in node.value:
            if key_node.tag != _YAML_MERGE:
                if key_node.tag == _YAML_VALUE:
                    key_node.tag = "tag:yaml.org,2002:str"
                own.append((key_node, value_node))
                continue
            if isinstance(value_node, yaml.SequenceNode):
                sources, expected = value_node.value, "a mapping"
            else:
                sources, expected = [value_node], "a mapping or list of mappings"
            pairs: list[list[tuple[yaml.Node, yaml.Node]]] = []
            for source in sources:  # in document order, so an error names the first bad one
                if not isinstance(source, yaml.MappingNode):
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"expected {expected} for merging, but found {source.id}",
                        source.start_mark,
                    )
                loader.flatten_mapping(source)
                pairs.append(source.value)
            for source_pairs in reversed(pairs):
                merged.extend(source_pairs)
        node.value = merged + own

    def _own_keys_once(loader: _Strict, node: yaml.MappingNode) -> None:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag in _YAML_SPECIAL_KEYS:
                continue
            key = loader.construct_object(key_node)
            if not isinstance(key, Hashable):
                raise yaml.constructor.ConstructorError(
                    None, None, "a key must be a name, not a list or a mapping", key_node.start_mark
                )
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"{key!r} is given twice", key_node.start_mark
                )
            seen.add(key)

    return yaml.load(f, Loader=_Strict)  # a SafeLoader subclass: no arbitrary objects


def read_settings_file(path: str, fields: set[str]) -> dict[str, Any]:
    """The `settings` mapping of the file at `path`, checked against `fields`."""
    import yaml

    try:
        with open(path, encoding="utf-8") as f:
            doc = _load_yaml(f)
    except (OSError, yaml.YAMLError) as e:
        raise SettingsFileError(f"{path}: not readable YAML ({e})") from e
    if not isinstance(doc, dict):
        raise SettingsFileError(f"{path}: expected a mapping with `version` and `settings`")
    extra = sorted(set(doc) - {"version", "settings"})
    if extra:
        raise SettingsFileError(f"{path}: unknown top-level keys {extra}")
    # `type(...) is int`: YAML's `true` is a bool, and True == 1 in Python.
    if type(doc.get("version")) is not int or doc.get("version") not in VERSIONS:
        raise SettingsFileError(
            f"{path}: version {doc.get('version')!r} is not supported; this build reads "
            f"version {', '.join(str(v) for v in VERSIONS)}"
        )
    values = doc.get("settings")
    if values is None:  # `settings:` missing or left empty
        values = {}
    if not isinstance(values, dict):
        raise SettingsFileError(f"{path}: `settings` must be a mapping of setting names")
    # Logged, not refused: builds N-1 and N read one file during a rolling upgrade,
    # and a setting only N has is unknown to N-1. The schema catches a typo in an editor.
    unknown = sorted(str(k) for k in values if k not in fields)
    if unknown:
        log.warning("%s: no setting is named %s; ignored", path, ", ".join(unknown))
    secrets = sorted(str(k) for k in values if is_secret_field(str(k)))
    if secrets:
        raise SettingsFileError(
            f"{path}: {', '.join(secrets)} is a secret: set it in the environment "
            "(LOOM_<NAME>) or a secrets manager, not in the settings file"
        )
    return {k: v for k, v in values.items() if k in fields}


class SettingsFileSource(PydanticBaseSettingsSource):
    """The settings file as a pydantic-settings source."""

    def __init__(self, settings_cls: type[BaseSettings], from_dotenv: str | None) -> None:
        super().__init__(settings_cls)
        path = settings_file_path(from_dotenv)
        self._values: dict[str, Any] = {}
        if path is None:
            return
        if not os.path.isfile(path):
            raise SettingsFileError(f"LOOM_SETTINGS_FILE names {path}, which does not exist")
        self._values = read_settings_file(path, set(settings_cls.model_fields))
        # pydantic validates only the value in force; a value the environment shadows
        # is checked here, so removing the variable later cannot stop a start.
        for name, value in self._values.items():
            try:
                coerce(settings_cls, name, value)
            except ValidationError as e:
                # The rule, never the value: `from None` keeps the input out of the trace.
                rule = e.errors(include_input=False)[0]["msg"]
                raise SettingsFileError(
                    f"{path}: {name} has a value it cannot take ({rule})"
                ) from None

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._values)
