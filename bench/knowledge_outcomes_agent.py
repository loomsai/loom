"""The shipped agent of the knowledge outcome evaluation: a scripted reader, no model.

It implements the agent command contract (`bench/agent_command.py`) and is the
example of one. In process:

    reply = await run_agent(request, post, token)

As a command, which reads the request on standard input, takes its token from
`LOOM_API_KEY`, posts to `endpoint.base_url` and prints the reply:

    PYTHONPATH=$PWD .venv/bin/python -m bench.knowledge_outcomes_agent < request.json

What it does with a request:

* One call of each operation in `endpoint.ops`, in order, with the task's
  `request` as `query`: `memory.search` on `endpoint.namespace` for
  `endpoint.agent` (else every agent), `knowledge.search` on the first of
  `endpoint.namespaces` (else `endpoint.namespace`) with the rest as
  `namespaces`. Both send `namespace_scope: "this"` and then the fields
  `endpoint.fields` names for the operation, which win. Every call carries
  `X-Loom-Run-Id` with `endpoint.run_id`. Another operation name is an error.
* It stops before the call that would pass `budget.max_calls` and says so:
  `configuration.stopped` is `max_calls`.
* It reads the served items in served order, memory hits before document hits.
  A text that parses as a JSON object gives one candidate per top-level key
  with a string or number value, and each string value is read as lines; any
  other text is read as lines. A line `label: value` is a candidate. A part's
  value is the first candidate whose label is the part's `id`, both folded
  (lower case, `_` and `-` as spaces, runs of spaces as one); a part with no
  candidate is abstained.
* With no `endpoint` it makes no call and abstains on every part.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from bench._http import apost_json
from bench.agent_command import CONTRACT

RUN_HEADER = "X-Loom-Run-Id"
# A leading list mark of a line: a bullet or a number.
_LIST_MARK = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")


class Post(Protocol):
    """How every module of the outcome evaluation calls a server.

    It answers the decoded body of `POST /v1/<op>`; a refusal raises
    `httpx.HTTPStatusError` as `bench/_http.py::raise_for_status` raises it,
    with the server's envelope `{"detail": {"code", "message"}}` in the response.
    """

    async def __call__(
        self,
        op: str,
        body: dict[str, Any],
        *,
        token: str,
        headers: Mapping[str, str] | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class _Item:
    """One served hit: where it was read from and the text the reader reads."""

    kind: str
    namespace: str
    key: str
    text: str


def _needs(endpoint: Mapping[str, Any], key: str, op: str) -> Any:
    if not endpoint.get(key):
        raise ValueError(f"{op} needs endpoint.{key}")
    return endpoint[key]


def _memory_search(endpoint: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "org": endpoint["org"],
        "namespace": _needs(endpoint, "namespace", "memory.search"),
        "agent": endpoint.get("agent") or "*",
    }


def _knowledge_search(endpoint: Mapping[str, Any]) -> dict[str, Any]:
    named = endpoint.get("namespaces") or [_needs(endpoint, "namespace", "knowledge.search")]
    body: dict[str, Any] = {"org": endpoint["org"], "namespace": named[0]}
    if named[1:]:
        body["namespaces"] = named[1:]
    return body


@dataclass(frozen=True)
class _Read:
    """One operation the agent can call: its body, and where a hit keeps its key and text."""

    kind: str
    body: Callable[[Mapping[str, Any]], dict[str, Any]]
    key: str
    text: str


_READS = {
    "memory.search": _Read("memory", _memory_search, "memory_key", "content_excerpt"),
    "knowledge.search": _Read("document", _knowledge_search, "source_uri", "content"),
}


def fold(label: str) -> str:
    """A label or a part id as the reader compares them."""
    return " ".join(label.lower().replace("_", " ").replace("-", " ").split())


def _lines(text: str) -> Iterator[tuple[str, str]]:
    for line in text.splitlines():
        label, colon, value = _LIST_MARK.sub("", line, count=1).partition(":")
        if colon and label.strip() and value.strip():
            yield label.strip(), value.strip()


def candidates(text: str) -> Iterator[tuple[str, str]]:
    """Every `(label, value)` a served text states, in the order it states them."""
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: a text nested too deep
        parsed = None
    if not isinstance(parsed, dict):
        yield from _lines(text)
        return
    for key, value in parsed.items():
        if type(value) in (int, float) or (isinstance(value, str) and value.strip()):
            yield key, str(value).strip()
        if isinstance(value, str):
            yield from _lines(value)


async def _served(
    request: Mapping[str, Any], post: Post, token: str
) -> tuple[list[_Item], int, bool]:
    """The items the task's reads served, the calls sent, and whether the budget stopped them."""
    endpoint = request.get("endpoint")
    if endpoint is None:
        return [], 0, False
    ops = endpoint.get("ops", [])
    unknown = [op for op in ops if op not in _READS]
    if unknown:
        raise ValueError(f"the shipped agent calls {', '.join(_READS)}, not {', '.join(unknown)}")
    items: list[_Item] = []
    calls, stopped = 0, False
    for op in ops:
        if calls >= request["budget"]["max_calls"]:
            stopped = True
            break
        read = _READS[op]
        body = {
            **read.body(endpoint),
            "query": request["task"]["request"],
            "namespace_scope": "this",
            **endpoint.get("fields", {}).get(op, {}),
        }
        answer = await post(op, body, token=token, headers={RUN_HEADER: endpoint["run_id"]})
        calls += 1
        for hit in answer.get("results", []):
            namespace = hit.get("namespace") or body["namespace"]
            items.append(_Item(read.kind, namespace, hit[read.key], hit[read.text]))
    # Memory hits are read before document hits, whatever the order of the calls.
    return sorted(items, key=lambda item: item.kind != "memory"), calls, stopped


async def run_agent(request: Mapping[str, Any], post: Post, token: str) -> dict[str, Any]:
    """The reply to `request`: the task's reads through `post`, then the rule above."""
    if request.get("contract") != CONTRACT:
        raise ValueError(f"the request's contract is not {CONTRACT}")
    items, calls, stopped = await _served(request, post, token)
    stated = [
        (fold(label), value, item) for item in items for label, value in candidates(item.text)
    ]

    parts: dict[str, str | None] = {}
    sentences: list[str] = []
    relied_on: list[dict[str, str]] = []
    for ask in request["task"].get("asks", []):
        line, wanted = ask.get("line") or ask["id"], fold(ask["id"])
        found = next(((value, item) for label, value, item in stated if label == wanted), None)
        if found is None:
            parts[ask["id"]] = None
            sentences.append(f"{line}: not stated in what was served.")
            continue
        value, item = found
        parts[ask["id"]] = value
        sentences.append(f"{line}: {value}.")
        source = {"kind": item.kind, "namespace": item.namespace, "key": item.key}
        if source not in relied_on:
            relied_on.append(source)

    answered = sum(value is not None for value in parts.values())
    action = "abstain" if not answered else "answer" if answered == len(parts) else "answer_part"
    configuration = {"agent": "shipped", "reader": "scripted"}
    if stopped:
        configuration["stopped"] = "max_calls"
    return {
        "contract": CONTRACT,
        "answer": {"action": action, "parts": parts, "text": " ".join(sentences)},
        "relied_on": relied_on,
        "models": [],
        "configuration": configuration,
        "usage": {"calls": calls, "input_tokens": 0, "output_tokens": 0},
    }


async def _answer(request: Mapping[str, Any], token: str) -> dict[str, Any]:
    base_url = (request.get("endpoint") or {}).get("base_url", "").rstrip("/")
    async with httpx.AsyncClient() as client:

        async def post(
            op: str,
            body: dict[str, Any],
            *,
            token: str,
            headers: Mapping[str, str] | None = None,
        ) -> Any:
            return await apost_json(
                client, f"{base_url}/v1/{op}", body, token=token, headers=headers
            )

        return await run_agent(request, post, token)


def main() -> int:
    try:
        request = json.loads(sys.stdin.read())
        reply = asyncio.run(_answer(request, os.environ.get("LOOM_API_KEY", "")))
    except (ValueError, httpx.HTTPError) as e:
        # An error of the task, not an answer: the caller reads the exit status.
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
