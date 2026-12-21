"""The person listing recorder follows the shapes the server's page store client reads, at
the rate it documents, and the ground truth the source contract page shows is one the
probes read.

The worker package is not installed beside the server's unit tests: the recorder is read
as text, and the probes module, which imports nothing outside the standard library, is
loaded from its file."""

from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from server.clients import notion

ROOT = Path(__file__).resolve().parents[2]
RECORDER = ROOT / "source_worker" / "qualification" / "record_person_listing.py"
PROBES = ROOT / "source_worker" / "loom_source_worker" / "person_listing.py"
PAGE = ROOT / "docs" / "architecture" / "source-contract.md"


def _constant(name: str) -> str:
    match = re.search(rf"^{name} = (.+)$", RECORDER.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None, f"{RECORDER.name} sets no {name}"
    return match.group(1)


def _probes(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("person_listing_probes", PROBES)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass resolves its annotations through its module's entry.
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_the_recorder_sends_the_server_clients_api_version() -> None:
    assert _constant("API_VERSION") == json.dumps(notion.API_VERSION)


def test_the_recorder_paces_requests_at_the_documented_rate() -> None:
    assert math.isclose(float(_constant("PACE_S")), 1 / notion.DOCUMENTED.rps)
    assert notion.DOCUMENTED.burst == 1  # one request at a time


def test_the_pages_ground_truth_example_is_one_the_probes_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    section = PAGE.read_text(encoding="utf-8").split("## Person listing", 1)[1]
    example = re.search(r"```json\n(.*?)```", section, re.DOTALL)
    assert example is not None, "the Person listing section shows no ground_truth.json"
    probes = _probes(monkeypatch)
    truth = probes.GroundTruth.from_json(json.loads(example.group(1)))
    assert truth.problems() == []
