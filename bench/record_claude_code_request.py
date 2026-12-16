"""Record what Claude Code sends with the Loom plugin, for the shipped arms' fixture.

The shipped arms of `bench/raw_sessions.py` replay Claude Code's Loom surface: its tool
search, where the plugin's hook context and the MCP instructions sit, the request
headers and how tool results are rendered. This script records those from a real
Claude Code run, so the bench copies them and never writes them by hand.

It runs `claude -p "<question>"` with the plugin loaded from this checkout, against
two local stubs, and no request leaves the machine:

* an Anthropic stub (`ANTHROPIC_BASE_URL`) that saves every request, the API key
  removed, and answers from a script: a `ToolSearch` call selecting a tool the
  listing lacks, one selecting `loom_search`, a `loom_search` call, then a text answer;
* a recording proxy (`LOOM_BASE_URL`) in front of a running Loom server, which saves
  each hook call (`POST /v1/<op>`) and each MCP exchange with its response.

A `node` shim first on `PATH` (the hooks' command lines start with `node`) notes the
`CLAUDE_*` and `LOOM_*` variable names each hook was started with, and the values of
the plugin's option variables other than the token. The run's working directory is an
empty folder named `work`, as the bench's hook homes are. A second run loads only a
plugin of the recorder's whose hooks print more than Claude Code shows whole, and
records the preview Claude Code puts in their place.

    PYTHONPATH=$PWD .venv/bin/python bench/record_claude_code_request.py \\
        --loom-url http://localhost:7790 --namespace <a namespace holding a few memories> \\
        --out bench/fixtures/claude_code_request.json

LOOM_API_KEY is the token the hooks run with. The fixture keeps Claude Code's own
system prompt and built-in tools only as their sizes and names: the shipped arms send
neither.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "integrations" / "claude-code-plugin"
QUESTION = "Why did we remove the response cache layer?"
SEARCH_QUERY = "response cache layer removed"
ANSWER = "Its invalidation bugs cost more than the latency it saved."
# Request headers that carry a credential: never written to the fixture.
SECRET_HEADERS = {"x-api-key", "authorization", "cookie"}
TOOL_SEARCH = "ToolSearch"
UNKNOWN_TOOL = "loom_no_such_tool"
# The shim's record of one node start, in a file of its own (starts run concurrently):
# argv, then the variable names, with values for Claude Code's own variables.
SHIM = """#!/bin/sh
f=$(mktemp "{log}/start.XXXXXX")
{{
  printf 'argv'; for a in "$@"; do printf '\\t%s' "$a"; done; printf '\\n'
  env | while IFS='=' read -r name value; do
    case "$name" in
      *TOKEN*|*SECRET*|*KEY*|LOOM_*) printf 'name\\t%s\\n' "$name" ;;
      CLAUDE_*) printf 'value\\t%s\\t%s\\n' "$name" "$value" ;;
    esac
  done
}} > "$f"
exec "{node}" "$@"
"""


class Capture:
    """What the two stubs saw, guarded by one lock (the servers are threaded)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.model_requests: list[dict[str, Any]] = []  # every POST /v1/messages
        self.replies: list[dict[str, Any]] = []  # what the stub answered each one
        self.hook_calls: list[dict[str, Any]] = []
        self.mcp: list[dict[str, Any]] = []
        self.other: list[str] = []


def _loop_requests(capture: Capture) -> list[dict[str, Any]]:
    """The agent loop's requests: the ones that carry tools."""
    return [r for r in capture.model_requests if r["body"].get("tools")]


def _tool_prefix(body: dict[str, Any]) -> str:
    match = re.search(r"(mcp__plugin_[\w-]+?__)loom_search\b", json.dumps(body))
    if not match:
        raise SystemExit("record: the request names no loom_search tool; is the plugin loaded?")
    return match.group(1)


def _scripted_reply(capture: Capture, body: dict[str, Any]) -> list[dict[str, Any]]:
    """The content of the stub's answer: the n-th loop request gets the n-th step. A
    selection of a name the listing lacks comes first, so the fixture shows how an
    unknown name is answered; then `loom_search` is selected and called."""
    if not body.get("tools"):
        return [{"type": "text", "text": "ok"}]
    step = len(_loop_requests(capture)) - 1
    prefix = _tool_prefix(body)
    if step in (0, 1):
        names = {t.get("name") for t in body["tools"]}
        if TOOL_SEARCH not in names:
            raise SystemExit("record: the loop request has no ToolSearch tool to call")
        wanted = UNKNOWN_TOOL if step == 0 else "loom_search"
        query = {"query": f"select:{prefix}{wanted}"}
        use_id = f"toolu_record_{step + 1}"
        return [{"type": "tool_use", "id": use_id, "name": TOOL_SEARCH, "input": query}]
    if step == 2:
        args = {"query": SEARCH_QUERY}
        return [
            {
                "type": "tool_use",
                "id": "toolu_record_3",
                "name": f"{prefix}loom_search",
                "input": args,
            }
        ]
    return [{"type": "text", "text": ANSWER}]


def _sse(content: list[dict[str, Any]], model: str, message_id: str) -> bytes:
    """The streamed form of a reply, as the Messages API sends it. Each reply has its own
    id: Claude Code merges consecutive replies that share one."""
    stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
    usage = {"input_tokens": 1000, "output_tokens": 20}
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        )
    ]
    for i, block in enumerate(content):
        start: dict[str, Any]
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events += [
            (
                "content_block_start",
                {"type": "content_block_start", "index": i, "content_block": start},
            ),
            ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
            ("content_block_stop", {"type": "content_block_stop", "index": i}),
        ]
    events += [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 20},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


Script = Callable[[Capture, dict[str, Any]], list[dict[str, Any]]]


def anthropic_stub(
    capture: Capture, script: Script = _scripted_reply
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            body = json.loads(raw or b"{}")
            path = urllib.parse.urlsplit(self.path).path
            if path.endswith("/count_tokens"):
                self._send(200, "application/json", b'{"input_tokens": 1000}')
                return
            if path != "/v1/messages":
                with capture.lock:
                    capture.other.append(f"POST {self.path}")
                self._send(404, "application/json", b"{}")
                return
            headers = {
                k.lower(): v for k, v in self.headers.items() if k.lower() not in SECRET_HEADERS
            }
            with capture.lock:
                capture.model_requests.append({"path": self.path, "headers": headers, "body": body})
                content = script(capture, body)
                capture.replies.append({"content": content})
                message_id = f"msg_record_{len(capture.replies)}"
            model = str(body.get("model") or "")
            if body.get("stream"):
                self._send(200, "text/event-stream", _sse(content, model, message_id))
                return
            stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
            reply = {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": content,
                "stop_reason": stop,
                "usage": {"input_tokens": 1000, "output_tokens": 20},
            }
            self._send(200, "application/json", json.dumps(reply).encode())

        def do_GET(self) -> None:
            with capture.lock:
                capture.other.append(f"GET {self.path}")
            self._send(404, "application/json", b"{}")

        def _send(self, status: int, kind: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def loom_proxy(capture: Capture, target: str) -> type[BaseHTTPRequestHandler]:
    upstream = urllib.parse.urlsplit(target)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _forward(self, method: str) -> None:
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            skip = {"host", "content-length", "connection", "accept-encoding"}
            headers = {k: v for k, v in self.headers.items() if k.lower() not in skip}
            host = upstream.hostname or "127.0.0.1"
            conn = http.client.HTTPConnection(host, upstream.port, timeout=120)
            conn.request(method, self.path, body=raw or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            path = urllib.parse.urlsplit(self.path).path
            self._note(method, path, raw, resp, data)
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            conn.close()

        def _note(
            self,
            method: str,
            path: str,
            raw: bytes,
            resp: http.client.HTTPResponse,
            data: bytes,
        ) -> None:
            def parsed(blob: bytes) -> Any:
                try:
                    return json.loads(blob) if blob else None
                except ValueError:
                    return blob.decode("utf-8", "replace")

            with capture.lock:
                if path.startswith("/v1/"):
                    capture.hook_calls.append(
                        {
                            "method": method,
                            "op": path.removeprefix("/v1/"),
                            "body": parsed(raw),
                            "status": resp.status,
                            "response": parsed(data),
                        }
                    )
                elif path == "/mcp":
                    sent = {
                        k.lower(): v
                        for k, v in self.headers.items()
                        if k.lower() not in SECRET_HEADERS
                    }
                    capture.mcp.append(
                        {
                            "query": urllib.parse.urlsplit(self.path).query,
                            "headers": sent,
                            "request": parsed(raw),
                            "status": resp.status,
                            "response": parsed(data),
                        }
                    )
                else:
                    capture.other.append(f"{method} {path} -> loom")

        def do_POST(self) -> None:
            self._forward("POST")

        def do_GET(self) -> None:
            self._forward("GET")

        def do_DELETE(self) -> None:
            self._forward("DELETE")

    return Handler


class StubServer(ThreadingHTTPServer):
    """A local stub the hooks call. The session start sends its reads side by side, more
    than the default backlog of 5: past it a connect is reset (macOS) and that read is
    lost."""

    request_queue_size = 128


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = StubServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def read_shim_log(folder: Path) -> list[dict[str, Any]]:
    """One entry per hook start (a node start whose script is under hooks/): its argv,
    the LOOM_* names and Claude Code's CLAUDE_* variables with their values."""
    starts: list[dict[str, Any]] = []
    for path in sorted(folder.glob("start.*")):
        start: dict[str, Any] = {"argv": [], "names": [], "values": {}}
        for line in path.read_text().splitlines():
            kind, _, rest = line.partition("\t")
            if kind == "argv":
                start["argv"] = rest.split("\t")
            elif kind == "name":
                start["names"].append(rest)
            elif kind == "value":
                name, _, value = rest.partition("\t")
                start["values"][name] = value
        if any("/hooks/" in a for a in start["argv"]):
            starts.append(start)
    return starts


# Where each part of Claude Code's context message starts. A part with a kind is the
# plugin's, or the Loom server's, and the shipped arms send it; an `own:` part is Claude
# Code's and is kept only as its size.
CONTEXT_PARTS = (
    # Claude Code heads a hook's plain stdout one way and a JSON answer's
    # additionalContext (the session start's, when it also shows the person a
    # systemMessage) the other.
    ("session_start", "SessionStart:startup hook success: "),
    ("session_start", "SessionStart hook additional context: "),
    ("own:environment", "# Environment\n"),
    ("deferred_tools", "The following deferred tools are now available via ToolSearch."),
    ("own:agent_types", "Available agent types for the Agent tool:"),
    ("mcp_instructions", "# MCP Server Instructions\n"),
    ("own:skills", "The following skills are available for use with the Skill tool:"),
    ("own:permissions", "While bypass permissions mode is active:"),
    ("prompt_submit", "UserPromptSubmit hook additional context: "),
    ("own:date", "Today's date is "),
)
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit")  # the events the shipped arms run
# Variables the recorder itself set for Claude Code: not part of what Claude Code gives.
RECORDER_VARIABLES = {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
# Claude Code's own process handles (its pid, its messaging socket, a per-session notes
# folder under the system temp folder): kept as names, since no other run can reuse them.
RUNTIME_VARIABLES = {"CLAUDE_PID", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_CHILD_NOTES_DIR"}
MCP_HEADERS_KEPT = (
    "accept",
    "content-type",
    "x-loom-call-origin",
    "x-loom-caller-type",
    "x-loom-tool-loading",
)


def context_sections(text: str, prefix: str) -> list[dict[str, Any]]:
    """Claude Code's context message cut into its parts, in order."""
    starts = sorted(
        (0 if text.startswith(marker) else text.find("\n\n" + marker) + 2, kind, marker)
        for kind, marker in CONTEXT_PARTS
        if text.startswith(marker) or "\n\n" + marker in text
    )
    if not starts or starts[0][0] != 0:
        raise SystemExit("record: the context message starts with a part this script does not know")
    sections = []
    for i, (at, kind, marker) in enumerate(starts):
        end = starts[i + 1][0] - 2 if i + 1 < len(starts) else len(text)
        part = text[at:end]
        if kind.startswith("own:"):
            sections.append({"kind": "own", "name": kind[4:], "chars": len(part)})
        elif kind == "deferred_tools":
            header, _, names = part.partition("\n")
            listed = names.split("\n")
            sections.append(
                {
                    "kind": kind,
                    "prefix": header + "\n",
                    "joiner": "\n",
                    "loom_tools": [n.removeprefix(prefix) for n in listed if n.startswith(prefix)],
                    "own_tools": [n for n in listed if not n.startswith(prefix)],
                }
            )
        elif kind == "mcp_instructions":
            head, _, instructions = part.partition("\n## plugin:")
            server, _, instructions = instructions.partition("\n")
            heading = f"{head}\n## plugin:{server}\n"
            sections.append({"kind": kind, "prefix": heading, "text": instructions})
        else:
            sections.append({"kind": kind, "prefix": marker, "text": part[len(marker) :]})
    missing = {"session_start", "deferred_tools", "mcp_instructions", "prompt_submit"} - {
        s["kind"] for s in sections
    }
    if missing:
        raise SystemExit(f"record: the context message lacks {sorted(missing)}")
    return sections


def _scrub(value: Any, swaps: Sequence[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in swaps:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_scrub(v, swaps) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v, swaps) for k, v in value.items()}
    return value


def _hook_env(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Per event, the variables Claude Code gave the hook: values, and the names of the
    ones that hold a secret (their values were never written down)."""
    hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    out: dict[str, Any] = {}
    for event in HOOK_EVENTS:
        args = [
            a.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT))
            for entry in hooks[event]
            for hook in entry["hooks"]
            for a in hook["args"]
        ]
        start = next((s for s in raw["hook_starts"] if s["argv"] == args[: len(s["argv"])]), None)
        if start is None:
            raise SystemExit(f"record: no {event} hook start was seen")
        kept = start["values"].keys() - RECORDER_VARIABLES - RUNTIME_VARIABLES
        values = {k: start["values"][k] for k in sorted(kept)}
        names_only = {n for n in start["names"] if n.startswith("CLAUDE_")}
        names_only |= start["values"].keys() & RUNTIME_VARIABLES
        out[event] = {"argv": start["argv"], "values": values, "names_only": sorted(names_only)}
    return out


# Two hook texts over the 10,000 characters Claude Code shows whole: one with no newline,
# one with a newline past the first 1,000 characters, where Claude Code ends its preview.
PREVIEW_TEXTS = {
    "SessionStart": "a" * 12_000,
    "UserPromptSubmit": "b" * 1_500 + "\n" + "c" * 10_000,
}
PREVIEW_HOOK = """import json, pathlib, sys
sys.stdin.read()
event = sys.argv[1]
text = json.loads((pathlib.Path(__file__).parent / "texts.json").read_text())[event]
print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
"""
PERSISTED_RE = re.compile(
    r"(<persisted-output>\n.*?\n\n[^\n]*\n)([abc\n]*)(\n\.\.\.\n</persisted-output>)", re.S
)


def _message_text(request: Mapping[str, Any]) -> str:
    """Every text block of a model request's messages, joined."""
    return "\n\n".join(
        b.get("text") or ""
        for m in request["body"]["messages"]
        for b in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}])
    )


def record_hook_preview(claude: str, env: Mapping[str, str], root: Path) -> dict[str, Any]:
    """How Claude Code shows a hook text over its limit: a second run with only a plugin of
    the recorder's whose hooks print PREVIEW_TEXTS, against a stub that answers "ok". The
    pointer text before the preview has the size, the paths and the event as markers."""
    plugin = root / "preview-plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    manifest = {"name": "loom-record-preview", "version": "0.0.0", "description": "recorder"}
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
    (plugin / "texts.json").write_text(json.dumps(PREVIEW_TEXTS))
    (plugin / "hook.py").write_text(PREVIEW_HOOK)
    hooks = {
        event: [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": sys.executable,
                        "args": [str(plugin / "hook.py"), event],
                    }
                ]
            }
        ]
        for event in PREVIEW_TEXTS
    }
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": hooks}))
    home = root / "preview-home"
    work = home / "work"
    for d in (work, home / ".claude", home / "tmp"):
        d.mkdir(parents=True)
    capture = Capture()
    stub = _serve(anthropic_stub(capture, lambda _capture, _body: [{"type": "text", "text": "ok"}]))
    run_env = {
        **env,
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{stub.server_address[1]}",
    }
    cmd = [claude, "-p", QUESTION, "--plugin-dir", str(plugin), "--output-format", "json"]
    cmd.append("--dangerously-skip-permissions")
    subprocess.run(
        cmd, cwd=work, env=run_env, capture_output=True, text=True, timeout=600, check=True
    )
    stub.shutdown()
    request, text = next(
        ((r, t) for r in capture.model_requests if PERSISTED_RE.search(t := _message_text(r))),
        (None, ""),
    )
    if request is None:
        raise SystemExit("record: no request showed a hook preview")
    project = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(work))
    session_id = request["headers"].get("x-claude-code-session-id", "")
    swaps = [(project, "<project>"), (str(home), "<home>")] + (
        [(session_id, "<session_id>")] if session_id else []
    )
    out: dict[str, Any] = {"kept_chars": {}, "size": {}}
    for match in PERSISTED_RE.finditer(text):
        head, kept, closing = match.groups()
        event = next(e for e in PREVIEW_TEXTS if f"-{e}-" in head)
        size = re.search(r"\((\d+(?:\.\d+)?KB)\)", head)
        if size is None:
            raise SystemExit("record: the hook preview names no size")
        out["kept_chars"][event] = len(kept)
        out["size"][event] = size.group(1)
        if event == "SessionStart":
            head = head.replace(f"({size.group(1)})", "(<size>)").replace(f"-{event}-", "-<event>-")
            out["head"], out["closing"] = _scrub(head, swaps), closing
    if set(out["kept_chars"]) != set(PREVIEW_TEXTS):
        raise SystemExit(f"record: hook previews seen for {sorted(out['kept_chars'])} only")
    return out


def freeze(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The committed fixture: Claude Code's Loom surface, its own parts as sizes and names."""
    from server.operations.registry import OPERATIONS_BY_NAME

    loop = [r for r in raw["model_requests"] if r["body"].get("tools")]
    first = loop[0]["body"]
    prefix = _tool_prefix(loop[-1]["body"])
    tools = first["tools"]
    builtin = [t["name"] for t in tools if t["name"] != TOOL_SEARCH and not t.get("defer_loading")]
    placeholder = next(t for t in tools if t.get("defer_loading"))
    user, context = first["messages"][0], first["messages"][1]
    loaded = next(t for t in loop[-1]["body"]["tools"] if t["name"] == f"{prefix}loom_search")
    replied = [
        b
        for m in loop[-1]["body"]["messages"][2:]
        if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"]
    ]
    results = [b for b in replied if b.get("type") == "tool_result"]
    note = next(b["text"] for b in replied if b.get("type") == "text")
    mcp_init = next(m for m in raw["mcp"] if (m["request"] or {}).get("method") == "initialize")
    mcp_call = next(m for m in raw["mcp"] if (m["request"] or {}).get("method") == "tools/call")
    hook_calls = [
        c
        for c in raw["hook_calls"]
        if c["method"] == "GET" or getattr(OPERATIONS_BY_NAME.get(c["op"]), "read_only", False)
    ]
    session_id = loop[0]["headers"].get("x-claude-code-session-id", "")
    fixture = {
        "claude_code_version": raw["claude_code_version"],
        "recorded_with": "bench/record_claude_code_request.py",
        "question": raw["question"],
        "search_query": raw["search_query"],
        "tool_prefix": prefix,
        "request": {
            "path": loop[0]["path"],
            "headers": {k: loop[0]["headers"][k] for k in ("anthropic-beta", "anthropic-version")},
            "body_keys": sorted(first),
            "own_system_chars": [len(b.get("text") or "") for b in first["system"]],
            "own_tools": builtin,
            "tool_search_tool": next(t for t in tools if t["name"] == TOOL_SEARCH),
            "placeholder_tool": placeholder,
        },
        "first_user": [
            {"question": True}
            if b.get("text") == raw["question"]
            else {"own_chars": len(b["text"])}
            for b in user["content"]
        ],
        "context_message": {
            "role": context["role"],
            "joiner": "\n\n",
            "sections": context_sections(context["content"][0]["text"], prefix),
        },
        "tool_search": {
            "no_match_text": results[0]["content"],
            "reference_result": results[1]["content"],
            "loaded_note": note,
            "loaded_tool": loaded,
        },
        "exchange": [
            {
                "tools": [t["name"] for t in r["body"]["tools"] if t["name"] not in builtin],
                "messages": r["body"]["messages"][2:],
            }
            for r in loop
        ],
        "mcp": {
            "endpoint_query": mcp_init["query"],
            "headers": {
                k: mcp_init["headers"][k] for k in MCP_HEADERS_KEPT if k in mcp_init["headers"]
            },
            "initialize": mcp_init["request"]["params"],
            "instructions": mcp_init["response"]["result"].get("instructions", ""),
            "call": mcp_call["request"]["params"],
            "structured_content": mcp_call["response"]["result"].get("structuredContent"),
            "rendered": results[2]["content"],
        },
        "hooks": _hook_env(raw),
        "hook_calls": hook_calls,
    }
    root = raw["root"]
    swaps = [
        (os.path.realpath(root) + "/home", "<home>"),
        (root + "/home", "<home>"),
        (str(PLUGIN_ROOT), "<plugin_root>"),
        (raw["loom_base_url"], "<loom_base_url>"),
        (os.path.expanduser("~"), "<user_home>"),
        (socket.getfqdn(), "<host>"),
        (socket.gethostname(), "<host>"),
    ]
    if session_id:
        swaps.append((session_id, "<session_id>"))
    scrubbed: dict[str, Any] = _scrub(fixture, swaps)
    return scrubbed


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--loom-url", required=True, help="the running Loom server the hooks call")
    p.add_argument("--org", default="dev")
    p.add_argument("--namespace", required=True, help="LOOM_NAMESPACE for the hooks")
    p.add_argument("--agent", default="lme-bench", help="LOOM_AGENT for the hooks")
    p.add_argument("--claude", default="claude", help="the Claude Code executable")
    p.add_argument("--out", required=True, help="the fixture to write")
    p.add_argument("--raw-out", default="", help="also write the whole capture here")
    args = p.parse_args()
    token = os.environ.get("LOOM_API_KEY", "")
    if not token:
        print("record: LOOM_API_KEY is not set", file=sys.stderr)
        return 2
    node = shutil.which("node")
    if not node:
        print("record: node is not on PATH", file=sys.stderr)
        return 2
    capture = Capture()
    model_stub = _serve(anthropic_stub(capture))
    proxy = _serve(loom_proxy(capture, args.loom_url))
    loom_base = f"http://127.0.0.1:{proxy.server_address[1]}"
    root = Path(tempfile.mkdtemp(prefix="loom-cc-record-"))
    home = root / "home"
    work = home / "work"
    shim_dir = root / "shim"
    for d in (work, shim_dir, home / ".claude", home / "tmp"):
        d.mkdir(parents=True)
    shim_log = root / "starts"
    shim_log.mkdir()
    shim = shim_dir / "node"
    shim.write_text(SHIM.format(log=shim_log, node=node))
    shim.chmod(0o755)
    env = {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model_stub.server_address[1]}",
        "ANTHROPIC_API_KEY": "sk-ant-record-stub",
        "ENABLE_TOOL_SEARCH": "true",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "LOOM_BASE_URL": loom_base,
        "LOOM_API_KEY": token,
        "LOOM_ORG": args.org,
        "LOOM_NAMESPACE": args.namespace,
        "LOOM_AGENT": args.agent,
        "LOOM_CLIENT": "claude-code",
        "LOOM_RUN_LEDGER": "off",
    }
    version = subprocess.run(
        [args.claude, "--version"], capture_output=True, text=True, env=env, check=True
    ).stdout.split()[0]
    cmd = [
        args.claude,
        "-p",
        QUESTION,
        "--plugin-dir",
        str(PLUGIN_ROOT),
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
    ]
    done = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=600)
    model_stub.shutdown()
    proxy.shutdown()
    raw = {
        "claude_code_version": version,
        "question": QUESTION,
        "search_query": SEARCH_QUERY,
        "root": str(root),
        "loom_base_url": loom_base,
        "model_requests": capture.model_requests,
        "replies": capture.replies,
        "hook_calls": capture.hook_calls,
        "mcp": capture.mcp,
        "other": capture.other,
        "hook_starts": read_shim_log(shim_log),
        "exit": done.returncode,
        "stderr": done.stderr[-4000:],
    }
    if args.raw_out:
        Path(args.raw_out).write_text(json.dumps(raw, indent=1))
    if done.returncode != 0:
        print(f"record: claude exited {done.returncode}: {done.stderr[-2000:]}", file=sys.stderr)
        return 1
    fixture = freeze(raw)
    fixture["hook_preview"] = record_hook_preview(args.claude, env, root)
    text = json.dumps(fixture, indent=1, ensure_ascii=False) + "\n"
    private = (token, "/Users/", str(root), socket.gethostname(), socket.getfqdn())
    leaked = [s for s in private if s in text]
    if leaked:
        print(f"record: the fixture still holds {len(leaked)} private string(s)", file=sys.stderr)
        return 1
    Path(args.out).write_text(text)
    shutil.rmtree(root, ignore_errors=True)
    print(
        f"record: {len(capture.model_requests)} model requests, {len(fixture['hook_calls'])} hook "
        f"calls kept, Claude Code {version}; wrote {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
