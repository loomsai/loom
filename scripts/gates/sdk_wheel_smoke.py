#!/usr/bin/env python3
"""Smoke-test an installed clickhouse-loom wheel, away from the repository.

The SDK's unit tests run inside the server's 3.12 environment, whose own
dependencies can hide one the SDK forgot to declare, and whose interpreter
hides stdlib the SDK's Python floor lacks. This script runs in a clean venv
holding only the wheel and its declared deps, on any supported Python: it
imports every submodule (an adapter whose framework is an absent extra must
fail with an ImportError naming it), sends a `memory.search` and a failing `memory.get`
through a mocked transport, runs `loom parity run` over the parity fixture of
`tests/unit/fixtures/parity/` against the parity tests' fake server and compares its report
with the fixture's, hashes the section corpus of `tests/fixtures/doc_sections/` with the SDK's
copy of the section split as its `expected.json` pins, and, given the wheel file, checks
it ships `py.typed` and the license.

    python scripts/gates/sdk_wheel_smoke.py [dist/clickhouse_loom-*.whl]

Checks raise SmokeFailure rather than `assert`, so `python -O` cannot turn
the smoke test into a pass.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib
import importlib.util
import io
import json
import os
import pkgutil
import sys
import tempfile
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import httpx
import loom
from loom import Agent, NotFound

HIT = {
    "memory_key": "k",
    "memory_type": "semantic",
    "content_excerpt": "x",
    "distance": 0.1,
    "similarity": 0.9,
    "score_components": {"sim": 0.9},
}


ROOT = Path(__file__).resolve().parents[2]
# The documents whose sections both the server and the SDK's copy must find.
CORPUS = ROOT / "tests" / "fixtures" / "doc_sections"
# The parity replay's recording, id map, the server's answers and the report they give.
PARITY = ROOT / "tests" / "unit" / "fixtures" / "parity"
# The parity tests' fake server, which answers from `PARITY`'s answers.
PARITY_FAKE = ROOT / "tests" / "unit" / "parity_fake.py"
# Each principal label of the fixture and the variable holding its token.
PARITY_LABELS = {"bot": "BOT_TOKEN", "person": "PERSON_TOKEN", "reference": "REF_TOKEN"}


class SmokeFailure(Exception):
    pass


def check(ok: bool, message: str) -> None:
    if not ok:
        raise SmokeFailure(message)


def check_wheel(path: str) -> None:
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
    check("loom/py.typed" in names, f"{path} lacks loom/py.typed")
    check(any(n.endswith(".dist-info/licenses/LICENSE") for n in names), f"{path} lacks LICENSE")


def handler(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/v1/memory.search":
        return httpx.Response(200, json={"results": [HIT]})
    return httpx.Response(
        404,
        json={"detail": {"code": "RESOURCE_NOT_FOUND", "message": "no such key"}},
        headers={"X-Request-Id": "r1"},
    )


async def exercise() -> None:
    async with Agent("o", "n", "bot", api_key="k", base_url="http://loom.test") as agent:
        await agent.transport._client.aclose()
        agent.transport._client = httpx.AsyncClient(
            base_url="http://loom.test", transport=httpx.MockTransport(handler)
        )
        hits = await agent.memory.search("q")
        got = [(h.memory_key, h.score_components) for h in hits]
        check(got == [("k", {"sim": 0.9})], f"memory.search decoded {got!r}")
        try:
            await agent.call("memory.get", {"memory_key": "missing"})
        except NotFound as e:
            got_err = (e.code, e.status, e.request_id)
            check(got_err == ("RESOURCE_NOT_FOUND", 404, "r1"), f"NotFound carried {got_err!r}")
        else:
            raise SmokeFailure("a 404 did not raise NotFound")


def parity_fake() -> ModuleType:
    """`tests/unit/parity_fake.py`, loaded by its path: the checkout stays off `sys.path`, so
    none of its packages stands in for a module the wheel lacks."""
    spec = importlib.util.spec_from_file_location("parity_fake", PARITY_FAKE)
    if spec is None or spec.loader is None:
        raise SmokeFailure(f"{PARITY_FAKE} does not load")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parity_run(out: Path, expected: int, *extra: str) -> None:
    """`loom parity run` over the fixture into `out`, which must exit `expected`; what the
    run printed goes into the failure's message."""
    from loom.cli import main

    argv = [
        "parity",
        "run",
        "--recording",
        str(PARITY / "recording.jsonl"),
        "--map",
        str(PARITY / "idmap.csv"),
        "--server",
        "http://parity.test",
        *(f"--principal-token={label}=env:{var}" for label, var in PARITY_LABELS.items()),
        "--k",
        "3",
        "--out",
        str(out),
        *extra,
    ]
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
        code = main(argv, prog="python -m loom")
    check(code == expected, f"loom parity run exited {code}: {printed.getvalue()[-500:]}")


def exercise_parity() -> None:
    fake = parity_fake()
    server = fake.ParityServer()
    real = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(server.handler)
        return real(*args, **kwargs)

    with (
        mock.patch.object(httpx, "AsyncClient", client),
        mock.patch.dict(os.environ, fake.TOKENS),
        tempfile.TemporaryDirectory() as tmp,
    ):
        # The whole fixture fails some gates, and its report is the one computed by hand.
        parity_run(Path(tmp, "all"), 1)
        written = Path(tmp, "all", "parity-report.json").read_text(encoding="utf-8")
        expected = (PARITY / "expected_report.json").read_text(encoding="utf-8")
        check(written == expected, "loom parity run wrote a report unlike expected_report.json")
        parity_run(Path(tmp, "passing"), 0, "--classes", "semantic,all_words,chat_history")


def check_section_split() -> None:
    from loom._section_split import hashed_sections

    expected = json.loads((CORPUS / "expected.json").read_text(encoding="utf-8"))
    for name, sections in expected.items():
        text = (CORPUS / name).read_bytes().decode("utf-8")
        got = [{**dataclasses.asdict(s), "path": list(s.path)} for s in hashed_sections(text)]
        check(got == sections, f"loom._section_split splits {name} unlike expected.json")


def import_submodules() -> None:
    for mod in pkgutil.walk_packages(loom.__path__, "loom."):
        try:
            importlib.import_module(mod.name)
        except ImportError as e:
            # A framework adapter needs its extra, and its error names it; no other
            # module may fail to import.
            adapter = mod.name.startswith("loom.integrations.")
            check(adapter and "pip install 'clickhouse-loom[" in str(e), f"{mod.name}: {e}")


def main(argv: list[str]) -> int:
    try:
        check(
            "site-packages" in loom.__file__, f"imported {loom.__file__}, not the installed wheel"
        )
        for wheel in argv:
            check_wheel(wheel)
        import_submodules()
        check_section_split()
        asyncio.run(exercise())
        exercise_parity()
    except SmokeFailure as e:
        print(f"sdk-wheel-smoke: FAIL — {e}", file=sys.stderr)
        return 1
    print(f"clickhouse-loom {loom.__version__} ok on Python {sys.version.split()[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
