"""Record a mapped server's tool definitions and results as test fixtures.

A person runs this where the connection lives, through that place's `ToolCaller`. It is
never run in CI:

    python source_worker/qualification/record_mapped.py \
        --caller package.module:factory --mapping mapping.json \
        --out source_worker/tests/fixtures/mapped/<server id> \
        --scope <id> --empty-scope <id> --document <id> --missing <id> --truncated <id> \
        [--denied <id>] [--name <text> ...] [--epoch <name> ...]

`factory()` returns the `ToolCaller`. The recorder lists the scope, which must fill
exactly two pages, lists what changed since, which must fit one page, lists the empty
scope and fetches the documents. It writes one file a call, each
`{name, arguments, result}`, beside `tools.json` (the mapped tools as advertised,
without their descriptions) and `expected.json` (what the reader makes of the
recording). With `--epoch e0` (or `e1`, ...) it writes into `<out>/<epoch>/`, the layout
of a spec's conformance fixtures. With `--epoch e0 --epoch e1` it records the epochs in
turn, the upstream before and after the changes the fixtures' manifest names: after
each one it waits for Enter while the person makes the next epoch's changes.

Every upstream id, every cursor and every given name is replaced by a neutral value,
the same wherever it recurs, in every epoch of one run, so the second page is still
asked for by the first page's cursor and a document keeps its value in `e1` when an
earlier one was deleted. A UUID is found in either spelling; any other value is
replaced as written and as a link spells it. A number is never replaced. Tool
definitions are not rewritten: their digest is what a mapping pins.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from loom_source_worker.mapping import PLACEHOLDER, Mapping, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import ReaderError, ToolCaller, ToolDefinition, ToolResult

# The calls of a recording, each in its own file.
CALLS = (
    "list_first",
    "list_second",
    "list_changed",
    "list_empty",
    "fetch",
    "fetch_missing",
    "fetch_truncated",
    "fetch_denied",
)
# The form of every id, cursor and name in a recording.
NEUTRAL = re.compile(r"(scope|doc|cursor|id|name)-\d{4}")
# A UUID in either spelling, with its dashes or without; group 1 holds the dash.
UUID_RE = re.compile(
    r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}(-?)[0-9a-fA-F]{4}\1[0-9a-fA-F]{4}\1[0-9a-fA-F]{4}\1"
    r"[0-9a-fA-F]{12}(?![0-9A-Za-z])"
)
_SECONDS = 120
# The name of an epoch directory, as `loom_source_worker.conformance.fixtures` reads it.
EPOCH = re.compile(r"[a-z0-9_-]{1,32}")


def upstream_ids(text: str) -> list[str]:
    """Every UUID in a text, with or without its dashes."""
    return [match.group(0) for match in UUID_RE.finditer(text)]


def spellings(value: str) -> list[str]:
    """A value as written and as a link spells it: with `_` for a space, percent-encoded,
    or both. A link that spells a space as `_` may keep a title's punctuation."""
    underscored = value.replace(" ", "_")
    return list(dict.fromkeys((value, underscored, quote(underscored), quote(value))))


def placed(template: Any, arguments: Any) -> dict[str, Any]:
    """The value a call carries at each placeholder of its template, outside lists."""
    if not isinstance(template, dict):
        return {}
    if PLACEHOLDER in template:
        return {template[PLACEHOLDER]: arguments}
    found: dict[str, Any] = {}
    for key, value in template.items():
        if isinstance(arguments, dict) and key in arguments:
            found.update(placed(value, arguments[key]))
    return found


def definition(entry: dict[str, Any]) -> ToolDefinition:
    """A tool as one entry of `tools/list` advertises it."""
    hint = entry.get("annotations", {}).get("readOnlyHint")
    return ToolDefinition(
        entry["name"], entry["inputSchema"], entry.get("outputSchema"), hint is True
    )


def _entry(tool: ToolDefinition) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": tool.name, "inputSchema": tool.input_schema}
    if tool.output_schema is not None:
        entry["outputSchema"] = tool.output_schema
    entry["annotations"] = {"readOnlyHint": tool.read_only}
    return entry


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class Replay:
    """A `ToolCaller` that answers from a recording and refuses every other call."""

    def __init__(self, directory: Path) -> None:
        self.tools = [definition(entry) for entry in _read(directory / "tools.json")]
        self.recorded: dict[str, Any] = {
            name: _read(directory / f"{name}.json")
            for name in CALLS
            if (directory / f"{name}.json").exists()
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[ToolDefinition]:
        return list(self.tools)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append((name, arguments))
        for call in self.recorded.values():
            if call["name"] == name and call["arguments"] == arguments:
                result = call["result"]
                texts = [block["text"] for block in result["content"]]
                return ToolResult(result.get("structuredContent"), texts, result["isError"])
        raise LookupError("no recording answers this call")


class _Tape:
    """Passes each call to the caller and keeps what was sent and what came back."""

    def __init__(self, caller: ToolCaller) -> None:
        self._caller = caller
        self.calls: list[dict[str, Any]] = []

    async def list_tools(self) -> list[ToolDefinition]:
        return await self._caller.list_tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        result = await self._caller.call_tool(name, arguments, deadline=deadline)
        raw: dict[str, Any] = {
            "content": [{"type": "text", "text": text} for text in result.texts],
            "isError": result.is_error,
        }
        if result.structured is not None:
            raw["structuredContent"] = result.structured
        self.calls.append({"name": name, "arguments": arguments, "result": raw})
        return result


class Neutral:
    """Replaces each upstream value by a neutral one, the same wherever it recurs: one
    instance for every epoch of a run."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    @staticmethod
    def _key(value: str) -> str:
        return value.replace("-", "").lower() if UUID_RE.fullmatch(value) else value

    def add(self, kind: str, value: str | None) -> None:
        if value and self._key(value) not in self._values:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._values[self._key(value)] = f"{kind}-{self._counts[kind]:04d}"

    def _uuid(self, match: re.Match[str]) -> str:
        self.add("id", match.group(0))
        return self._values[self._key(match.group(0))]

    def scrub(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: self.scrub(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        if not isinstance(value, str):
            return value
        value = UUID_RE.sub(self._uuid, value)
        for known in sorted(self._values, key=len, reverse=True):
            for spelling in spellings(known):
                value = value.replace(spelling, self._values[known])
        return value


async def expected(mapping: Mapping, out: Path, scope: str, document: str) -> dict[str, Any]:
    """What the reader makes of the written recording, as `expected.json` holds it:
    every listed document, and the fetched one with the hash of its text."""
    reader = MappedReader(mapping, Replay(out), items=[], scope=scope)
    deadline = asyncio.get_running_loop().time() + _SECONDS
    documents: dict[str, dict[str, str]] = {}
    async for page in reader.list_since(None, full=True, deadline=deadline):
        for item in page.items:
            documents[item.id] = {
                "id": item.id,
                "title": item.title,
                "text_sha256": "",
                "link": item.link,
                "revision": item.revision,
                "modified_at": item.modified_at,
            }
    fetched = await reader.fetch(document, deadline=deadline)
    documents[fetched.id] = {
        "id": fetched.id,
        "title": fetched.title,
        "text_sha256": hashlib.sha256(fetched.text.encode()).hexdigest(),
        "link": fetched.link,
        "revision": fetched.revision,
        "modified_at": fetched.modified_at,
    }
    return {"documents": list(documents.values())}


async def record(
    caller: ToolCaller,
    mapping: Mapping,
    out: Path,
    *,
    scope: str,
    empty_scope: str,
    document: str,
    missing: str,
    truncated: str,
    denied: str | None = None,
    names: Sequence[str] = (),
    neutral: Neutral | None = None,
) -> None:
    """Record into `out`, replacing values through `neutral`: pass an earlier epoch's,
    so that one upstream value keeps one neutral value in both."""
    listing = mapping.listing
    if listing is None:
        raise SystemExit("the recorder needs a mapping with a listing")
    tape, neutral = _Tape(caller), neutral or Neutral()
    files: dict[str, dict[str, Any]] = {}
    deadline = asyncio.get_running_loop().time() + _SECONDS
    mapped = (mapping.fetch.tool, listing.tool)
    tools = [tool for tool in await tape.list_tools() if tool.name in mapped]

    reader = MappedReader(mapping, tape, items=[], scope=scope)
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    if len(tape.calls) != 2 or json.loads(pages[-1].checkpoint)["cursor"] is not None:
        raise SystemExit("the scope must list in exactly two pages")
    files["list_first"], files["list_second"] = tape.calls
    if listing.changed_since:
        pages += [
            page
            async for page in reader.list_since(pages[-1].checkpoint, full=False, deadline=deadline)
        ]
        # One file holds the changed listing: a second page of it would not replay.
        if len(tape.calls) != 3:
            raise SystemExit("the changed listing must fit one page")
        files["list_changed"] = tape.calls[2]
    before = len(tape.calls)
    nothing = MappedReader(mapping, tape, items=[], scope=empty_scope)
    if any([page.items async for page in nothing.list_since(None, full=True, deadline=deadline)]):
        raise SystemExit("the empty scope lists a document")
    files["list_empty"] = tape.calls[before]

    fetches = {"fetch": document, "fetch_missing": missing, "fetch_truncated": truncated}
    if denied is not None:
        fetches["fetch_denied"] = denied
    for name, document_id in fetches.items():
        before = len(tape.calls)
        try:
            await reader.fetch(document_id, deadline=deadline)
        except ReaderError:
            # The missing, cut and denied documents are recorded as the refusals they are.
            if name == "fetch" or len(tape.calls) == before:
                raise
        files[name] = tape.calls[before]

    for value in (scope, empty_scope):
        neutral.add("scope", value)
    for value in [item.id for page in pages for item in page.items] + list(fetches.values()):
        neutral.add("doc", value)
    for call in tape.calls:
        neutral.add("cursor", placed(listing.arguments, call["arguments"]).get("cursor"))
    for value in names:
        neutral.add("name", value)

    scrubbed = {name: neutral.scrub(call) for name, call in files.items()}
    upstream = [scope, empty_scope, *fetches.values(), *names]
    held = [spelling for value in upstream for spelling in spellings(value)]
    for name, call in scrubbed.items():
        text = json.dumps(call, ensure_ascii=False)
        # Nothing is written while a call still holds what was to be replaced.
        if upstream_ids(text) or any(spelling in text for spelling in held):
            raise SystemExit(f"{name} still holds an upstream id or name")
    write_json(out / "tools.json", [_entry(tool) for tool in tools])
    for name, call in scrubbed.items():
        write_json(out / f"{name}.json", call)
    made = await expected(mapping, out, neutral.scrub(scope), neutral.scrub(document))
    write_json(out / "expected.json", made)


def _epoch(name: str) -> str:
    """An epoch's directory name, as a fixtures manifest lists it."""
    if not EPOCH.fullmatch(name):
        raise argparse.ArgumentTypeError("an epoch is 1-32 of a-z, 0-9, _ and -")
    return name


def main() -> None:
    parser = argparse.ArgumentParser(description="Record a mapped server as test fixtures.")
    parser.add_argument("--caller", required=True, help="package.module:factory")
    parser.add_argument("--mapping", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    for flag in ("--scope", "--empty-scope", "--document", "--missing", "--truncated"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--denied")
    parser.add_argument("--name", action="append", default=[])
    parser.add_argument(
        "--epoch",
        type=_epoch,
        action="append",
        default=[],
        help="write into <out>/<epoch>/; several are recorded in turn",
    )
    args = parser.parse_args()
    module, _, factory = args.caller.partition(":")
    caller = getattr(importlib.import_module(module), factory)()
    mapping = load(args.mapping.read_bytes())

    async def recorded() -> None:
        neutral = Neutral()
        for at, epoch in enumerate(args.epoch or [""]):
            if at:
                await asyncio.to_thread(input, f"Make the changes of {epoch}, then press Enter: ")
            await record(
                caller,
                mapping,
                args.out / epoch,
                scope=args.scope,
                empty_scope=args.empty_scope,
                document=args.document,
                missing=args.missing,
                truncated=args.truncated,
                denied=args.denied,
                names=args.name,
                neutral=neutral,
            )

    asyncio.run(recorded())


if __name__ == "__main__":
    main()
