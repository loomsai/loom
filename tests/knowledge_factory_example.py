"""What the unit and the integration tests of `sdk/python/examples/knowledge_factory.py`
share: the loaded example and the form in which two result documents are compared."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

EXAMPLE = Path(__file__).resolve().parents[1] / "sdk/python/examples/knowledge_factory.py"

# The values that differ between two runs of every case: ids, names and the address.
RUN = frozenset(
    {
        "id",
        "marker",
        "base_url",
        "org",
        "team_namespace",
        "reporter_namespace",
        "namespace",
        "doc_id",
        "request_id",
    }
)
# What differs between two runs, by case. The default loop adds hashes, versions, the
# revision a report was resolved with, waits, the ids of its correction's attempts with
# the hash of each plan, and over MCP the session's id and the run a read was filed
# under. The two-source case adds the names of the collections a run created, the ids of
# its runs, each document revision and the wait after a revoke. The dispute case loads
# no document and adds the versions and hashes of its definitions, the promotion, the ids
# of its two runs and the actor an allow is recorded under. A run of the default loop
# with an agent command adds the program's file name and the version the curator's task
# names.
VOLATILE = {
    "correction": RUN
    | {
        "version",
        "sha256",
        "run_id",
        "report_id",
        "resolution_revision",
        "promotion_event",
        "promotion_events",
        "audit_request_id",
        "waited_ms",
        "correction_id",
        "correction_ids",
        "plan_sha256",
        "mcp_session_id",
        "filed_under",
        "command",
        "reported_version",
    },
    "two-source": RUN | {"collections", "run_id", "revision", "wait_ms"},
    "dispute": (RUN - {"doc_id"})
    | {"version", "sha256", "run_id", "promotion_event", "allowed_by"},
}
# What differs between two runs inside the entry of one opt-in stage, by the stage: the
# usage report of the skill stage counts principals as a lower bound and holds the time
# of the last fetch, the required-suite stage records the sentence the server gave for
# each acceptance it held, and the use-guidance stage records the hits a search served,
# every reason on a hit and the step the server decided for the published definition.
# Outside that entry the names are compared as they are.
STAGE_VOLATILE = {
    "use-guidance": frozenset({"hits", "reply", "definition", "reasons"}),
    "skill": frozenset({"subjects", "last_at"}),
    "required-suite": frozenset({"reason"}),
}
# A list of names or ids, compared by its length.
COUNTED = frozenset({"promotion_events", "collections", "correction_ids"})
# The file under the fixture folder that holds each case's expected result.
EXPECTED = {
    "correction": "expected.json",
    "two-source": "two-source/expected.json",
    "dispute": "dispute/expected.json",
}
# The file that holds what a flag adds to a case's expected result, by case and flag.
OVERLAYS: dict[str, dict[str, str]] = {
    "correction": {
        "--transport mcp": "stage-mcp-run/expected.json",
        "--stage recurrence": "stage-recurrence/expected.json",
        "--stage use-guidance": "stage-use-guidance/expected.json",
        "--stage stewardship": "stage-stewardship/expected.json",
        "--stage skill": "stage-skill/expected.json",
        "--stage required-suite": "stage-required-suite/expected.json",
        "--stage review-policy": "stage-review-policy/expected.json",
    },
    "two-source": {"--stage revoked-access": "two-source/expected-revoked-access.json"},
    "dispute": {},
}


def overlaid(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """The expected result `base` with what the overlay `over` adds, field by field of
    the top level: the items of a list after the base's, the entries of an object over
    the base's, and any other value in the base's place."""
    out = copy.deepcopy(base)
    for name, value in over.items():
        if isinstance(value, list):
            out[name] = [*out.get(name, []), *value]
        elif isinstance(value, dict):
            out[name] = {**out.get(name, {}), **value}
        else:
            out[name] = value
    return out


def siblings() -> list[Path]:
    """The modules of the example beside the entry. A test that loops over none would
    pass without checking anything, so there is at least one."""
    found = sorted(EXAMPLE.parent.glob("knowledge_factory_*.py"))
    assert found
    return found


def load_example(file_name: str = EXAMPLE.name) -> ModuleType:
    """The module `file_name` beside the entry, by default the entry, under a name of its
    own. It stays in `sys.modules`: a dataclass resolves its annotations through it."""
    path = EXAMPLE.parent / file_name
    spec = importlib.util.spec_from_file_location(f"{path.stem}_example", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def comparable(value: Any, case: str = "correction", stage: str = "") -> Any:
    """`value`, a result of `case` or a part of one, with every volatile value replaced
    by its field name, and without the request ids of a stage, whose count grows with
    every repeated read. Inside the entry of `stage`, or of the stage an entry names,
    the volatile names of that stage are replaced too. An empty value stays empty, so a
    check that carries no request id is told from one that does."""
    if isinstance(value, list):
        return [comparable(item, case, stage) for item in value]
    if not isinstance(value, dict):
        return value
    named = value.get("stage")
    stage = stage or (named if isinstance(named, str) else "")
    volatile = VOLATILE[case] | STAGE_VOLATILE.get(stage, frozenset())
    out: dict[str, Any] = {}
    for name, item in value.items():
        if name == "request_ids":
            continue
        if name in volatile and item not in ("", None):
            out[name] = [f"<{name}>" for _ in item] if name in COUNTED else f"<{name}>"
        else:
            out[name] = comparable(item, case, stage)
    return out
