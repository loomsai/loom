"""A fake Loom server and Anthropic API for the agent-answerer tests (bench/raw_sessions.py).

One httpx.MockTransport serves both. The Loom side keeps what each namespace was sent and
answers every op the stage calls; `cost.summary` reports each op at the count it received,
so an item's charge settles. Its MCP endpoint serves the shipped arms: the plugin listing
this checkout builds, and `loom_search` / `loom_conversation_search` answered with the
namespace's turns. As on the server, `loom_search` drops its namespace argument and
searches the bearer's default namespace: a token minted with `/v1/me/service_accounts.create`
defaults to its namespace when that was registered as a memory namespace, the bench token
to its name before `*`. The Anthropic side scripts the agent (an isolated arm calls every
search tool it has, then answers; a shipped arm selects `loom_search` with tool search,
calls it, then answers), the official judge (yes when the answer says RIGHT), the
full-history reader and the token counter. `log` keeps every request in order, so a test
reads what was sent and when.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from bench.agent_arms import claude_code, plugin_descriptors
from bench.agent_loop import TOOL_SEARCH
from bench.raw_sessions import DatasetItem, JudgeOut, Question, Thread, Turn
from server.operations.registry import OPERATIONS_BY_NAME

MODEL = "claude-sonnet-5-5"
EMBEDDER = "text-embedding-3-small"
CLAIMS = {
    "consumer": "eval-raw-vs-extracted",
    "traffic_class": "bench",
    "org": "dev",
    "namespaces": ["bench-raw-vs-extracted-home", "*"],
}
MEMORY_SEARCH = OPERATIONS_BY_NAME["memory.search"].mcp_tool_name
CONVERSATION_SEARCH = OPERATIONS_BY_NAME["conversation.search"].mcp_tool_name
JUDGE_MARK = "Answer yes or no only."
MCP_INSTRUCTIONS = "`loom_search` recalls saved memory."
MCP_SESSION = "mcp-session-1"
# Latencies in the yielding world.
MODEL_CALL_S = 0.005
EXTRACTION_CALL_S = 0.05
IMPORT_CALL_S = 0.001
# The calls the harness bounds together under the server's pool.
INGEST_OPS = ("memory.set_from_messages", "conversation.create", "conversation.import")


def jwt(claims: Mapping[str, Any]) -> str:
    """An unsigned JWT carrying `claims`: the harness reads them, the server verifies."""

    def part(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part(dict(claims))}.signature"


def make_item(
    qid: str, *, qtype: str = "single-session-user", start: datetime | None = None
) -> DatasetItem:
    """Two threads of two turns; the gold is the first turn of thread `a`."""
    start = start or datetime(2023, 5, 1, 10, 0, tzinfo=UTC)
    threads, bodies = [], []
    for s in ("a", "b"):
        sid = f"{qid}-{s}"
        turns = tuple(
            Turn(role, f"{qid} {s} {role} said tea", start + timedelta(seconds=k), f"{sid}:{k}")
            for k, role in enumerate(("user", "assistant"))
        )
        threads.append(Thread(sid, f"Session {s}", turns))
        bodies.append(
            {
                "org": "dev",
                "namespace": "",
                "agent": "lme-bench",
                "user_id": "-",
                "messages": [{"role": t.role, "content": t.content} for t in turns],
                "max_tokens": 4096,
                "session_id": sid,
                "observation_date": "2023-05-01",
            }
        )
    q = Question(
        qid=qid,
        text=f"What did I drink in {qid}?",
        date="2023/05/30 (Tue) 10:00",
        date_iso="2023-05-30",
        qtype=qtype,
        gold_sessions=frozenset({f"{qid}-a"}),
        gold_refs=frozenset({f"{qid}-a:0"}),
        abstention="_abs" in qid,
        payload={"answer": "tea"},
    )
    return DatasetItem(qid, qid, tuple(bodies), tuple(threads), (q,))


@dataclass
class FakeAdapter:
    """A harness side with no network of its own: the judge reads RIGHT in the answer."""

    world: FakeWorld
    harness: str = "longmemeval"
    title: str = "LongMemEval-S"
    prefix: str = "lme"
    writer_agent: str = "lme-bench"
    ingest_sequential: bool = False
    scale: str = ""
    gate_kind: str = "majority"
    margin_pp: float | None = -3.0
    expectations: Mapping[str, str] = field(
        default_factory=lambda: {"single-session-user": "raw>=extracted"}
    )
    command_args: str = "--dataset data.json"
    calibration_usd: float = 0.5
    full_context_usd: float = 0.02

    def extraction_body_sha256(self) -> str:
        return "e" * 64

    async def judge(
        self, client: httpx.AsyncClient, q: Question, answer: str, model: str
    ) -> JudgeOut:
        self.world.log.append(("judge", {"question": q.qid, "model": model}))
        label = "CORRECT" if "RIGHT" in answer else "WRONG"
        return JudgeOut(label, None, "", {"prompt_tokens": 100, "completion_tokens": 2})

    async def calibrate(
        self, client: httpx.AsyncClient, model: str, item_ids: Any
    ) -> tuple[dict[str, Any] | None, float]:
        self.world.log.append(("calibrate", {"items": list(item_ids)}))
        summary = {"tpr": 0.95, "fpr": 0.05, "n_pos": 100, "n_neg": 100, "judge_model": model}
        return summary, self.calibration_usd

    async def full_context_row(
        self, client: httpx.AsyncClient, item_id: str, model: str, sem: Any
    ) -> tuple[dict[str, Any], float]:
        self.world.log.append(("full_context", {"item": item_id}))
        row = {
            "question_id": item_id,
            "question_type": "single-session-user",
            "judge_label": "CORRECT",
            "reader_prompt_tokens": 5000,
            "reader_completion_tokens": 50,
        }
        return row, self.full_context_usd


Override = Callable[[dict[str, Any]], httpx.Response | None]


class FakeWorld:
    def __init__(
        self,
        *,
        wrong_arms: tuple[str, ...] = (),
        server_model: str = MODEL,
        yields: bool = False,
    ) -> None:
        self.log: list[tuple[str, dict[str, Any]]] = []
        self.received: defaultdict[str, Counter[str]] = defaultdict(Counter)  # ns -> op -> n
        self.turns: defaultdict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        self.keys: defaultdict[str, list[str]] = defaultdict(list)  # ns -> memory keys
        # ns -> the (agent, user_id, session_id) of each memory written
        self.memories: defaultdict[str, list[tuple[str, str, str]]] = defaultdict(list)
        self.erased: list[str] = []
        self.ingest_in_flight = 0  # extraction and import calls being answered now
        self.most_ingest_in_flight = 0
        self.overrides: dict[str, Override] = {}
        self.wrong_arms = set(wrong_arms)  # arms whose agent answers MISS
        self.server_model = server_model
        self.yields = yields  # each request yields to the event loop, as a network call does
        self.mcp_errors: set[str] = set()  # MCP tools that answer isError
        self.mcp_refused: dict[str, str] = {}  # MCP tool -> the field its validation refuses
        self.kinds: dict[str, str] = {}  # ns -> the kind it was registered with
        self.minted: dict[str, str] = {}  # token minted from the bench token -> its namespace
        self.revoked: list[str] = []  # names of the minted tokens revoked
        self.anthropic_headers: list[dict[str, str]] = []
        self.refuse_tool_references = False  # count_tokens answers 400 to a tool_reference

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle_async if self.yields else self.handle)

    async def handle_async(self, request: httpx.Request) -> httpx.Response:
        # As on a real run: an extraction takes longest, a model call longer than any
        # other Loom call, so one item's ingest can run under another's loops.
        delay = 0.0
        op = request.url.path.removeprefix("/v1/")
        if request.url.host == "api.anthropic.com":
            delay = MODEL_CALL_S
        elif op == "memory.set_from_messages":
            delay = EXTRACTION_CALL_S
        elif op in INGEST_OPS:
            delay = IMPORT_CALL_S
        if op not in INGEST_OPS:
            await asyncio.sleep(delay)
            return self.handle(request)
        self.ingest_in_flight += 1
        self.most_ingest_in_flight = max(self.most_ingest_in_flight, self.ingest_in_flight)
        try:
            await asyncio.sleep(delay)
            return self.handle(request)
        finally:
            self.ingest_in_flight -= 1

    def ops(self, name: str) -> list[dict[str, Any]]:
        return [body for op, body in self.log if op == name]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.anthropic.com":
            return self._anthropic(request)
        if request.url.path == "/mcp":
            return self._mcp(request)
        if request.method == "GET":
            self.log.append(("health", {}))
            return httpx.Response(200, json={"status": "ok"})
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.log.append((op, body))
        override = self.overrides.get(op)
        if override is not None:
            reply = override(body)
            if reply is not None:
                return reply
        if op not in ("cost.summary", "namespace.register", "erasure.request") and not (
            op.startswith("me/")
        ):
            self.received[str(body.get("namespace") or "")][op] += 1
        handler = getattr(self, "_" + op.replace(".", "_").replace("/", "_"))
        return httpx.Response(200, json=handler(body))

    # ------------------------------------------------------------ Loom ops

    def _namespace_register(self, body: dict[str, Any]) -> dict[str, Any]:
        # As the server: a bench traffic class with no kind named registers kind bench.
        self.kinds[body["namespace"]] = body.get("kind") or "bench"
        return {"namespace": body["namespace"]}

    def _me_service_accounts_create(self, body: dict[str, Any]) -> dict[str, Any]:
        (ns,) = body["namespaces"]
        token = f"token-{len(self.minted) + 1}"
        self.minted[token] = ns
        # As the server: only a memory namespace becomes a token's default.
        default = ns if self.kinds.get(ns) == "memory" else ""
        return {"token": token, "name": body["name"], "namespaces": [ns], "saves_to": default}

    def _me_service_accounts_revoke(self, body: dict[str, Any]) -> dict[str, Any]:
        self.revoked.append(body["name"])
        return {"revoked": True}

    def default_namespace(self, authorization: str) -> str:
        """The namespace a bearer's unaddressed call lands in: a minted token's own, else
        the bench token's name before `*`."""
        token = authorization.removeprefix("Bearer ")
        if token in self.minted:
            return self.minted[token]
        return str(CLAIMS["namespaces"][0])

    def _namespace_get(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"namespace": body["namespace"], "effective_retention_conversations_days": 0}

    def _conversation_set_logging(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"enabled": True}

    def _conversation_create(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"thread_id": body["thread_id"]}

    def _conversation_import(self, body: dict[str, Any]) -> dict[str, Any]:
        self.turns[(body["namespace"], body["thread_id"])].append(body)
        return {"stored": True, "indexed": True, "msg_id": body["msg_id"]}

    def _conversation_search(self, body: dict[str, Any]) -> dict[str, Any]:
        hits = []
        for (ns, thread), turns in sorted(self.turns.items()):
            if ns != body["namespace"]:
                continue
            for k, t in enumerate(turns):
                hits.append(
                    {
                        "ref": f"session:{thread}#{k + 1}",
                        "thread_id": thread,
                        "role": t["role"],
                        "content": t["content"],
                        "match": "lexical",
                        "score": 1.0,
                    }
                )
        return {"hits": hits[: int(body.get("top_k") or 5)], "ignored_args": []}

    def _conversation_get(self, body: dict[str, Any]) -> dict[str, Any]:
        thread = body["ref"].removeprefix("session:").split("#")[0]
        turns = self.turns.get((body["namespace"], thread), [])
        return {"turns": [{"role": t["role"], "content": t["content"]} for t in turns]}

    def _memory_set_from_messages(self, body: dict[str, Any]) -> dict[str, Any]:
        key = f"fact-{body['session_id']}"
        self.keys[body["namespace"]].append(key)
        identity = (body["agent"], body.get("user_id", "-"), body["session_id"])
        self.memories[body["namespace"]].append(identity)
        return {
            "written": [{"memory_key": key}],
            "tokens_in": 1000,
            "tokens_out": 100,
            "cached_tokens_in": 0,
            "segments": 1,
        }

    def _memory_search(self, body: dict[str, Any]) -> dict[str, Any]:
        keys = self.keys.get(body["namespace"], [])
        return {
            "results": [
                {"memory_key": k, "content": f"user drank tea ({k})", "source": "memory"}
                for k in keys
            ]
        }

    def _memory_list(self, body: dict[str, Any]) -> dict[str, Any]:
        # As the server counts: an identity axis the body leaves out is "-", and "*" on an
        # axis drops it from the match.
        asked = (body["agent"], body.get("user_id", "-"), body.get("session_id", "-"))
        total = sum(
            all(want in ("*", have) for want, have in zip(asked, row, strict=True))
            for row in self.memories.get(body["namespace"], [])
        )
        return {"total": total, "namespace_version": 1}

    def _cost_summary(self, body: dict[str, Any]) -> dict[str, Any]:
        rows = []
        for op, n in sorted(self.received.get(body["namespace"], Counter()).items()):
            row = {"operation": op, "model": "", "ops": n, "tokens": 0, "embed_tokens": 0}
            if op == "memory.set_from_messages":
                row.update(model=self.server_model, tokens=1100 * n, cost_usd=0.01 * n)
            elif op in ("conversation.import", "memory.search", "conversation.search"):
                row.update(model=EMBEDDER, embed_tokens=50 * n, cost_usd=0.0001 * n)
            else:
                row["cost_usd"] = 0.0
            rows.append(row)
        return {"rows": rows}

    def _erasure_request(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["scope_type"] == "namespace":
            self.erased.append(body["scope_value"])
        else:
            self.erased += json.loads(body["scope_value"])["namespaces"]
        return {"request_id": f"er-{len(self.erased)}"}

    # ------------------------------------------------------------ MCP (shipped arms)

    def _mcp(self, request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            self.log.append(("mcp.delete", {"session": request.headers.get("mcp-session-id")}))
            return httpx.Response(200)
        message = json.loads(request.content)
        method, params = message["method"], message.get("params") or {}
        self.log.append((f"mcp.{method}", {"headers": dict(request.headers), "params": params}))
        if "id" not in message:  # a notification
            return httpx.Response(202)
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": params["protocolVersion"]}
            result["instructions"] = MCP_INSTRUCTIONS
            headers = {"Mcp-Session-Id": MCP_SESSION}
        elif method == "tools/list":
            result, headers = {"tools": plugin_descriptors()}, {}
        else:
            home = self.default_namespace(request.headers["authorization"])
            result, headers = self._mcp_call(params["name"], params["arguments"], home), {}
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        # Streamable HTTP answers a request as one server-sent event.
        body = f"event: message\ndata: {json.dumps(answer)}\n\n"
        return httpx.Response(
            200, text=body, headers={**headers, "content-type": "text/event-stream"}
        )

    def _mcp_call(self, tool: str, args: dict[str, Any], home: str) -> dict[str, Any]:
        if tool == CONVERSATION_SEARCH:
            op, ns = "conversation.search", args["namespace"]
        else:
            # As the server: `loom_search` drops a namespace argument and searches the
            # token's default.
            op, ns = "search.query", home
        if tool in self.mcp_errors:
            return {"content": [{"type": "text", "text": f"{tool} failed"}], "isError": True}
        if tool in self.mcp_refused:
            # The server's answer to arguments that failed validation (`arg_feedback`).
            field = self.mcp_refused[tool]
            error = {"type": "literal_error", "loc": [field], "msg": "Input should be 'this'"}
            data = {"code": "VALIDATION_FAILED", "errors": [error]}
            text = f"{tool}: invalid arguments.\n{field}: Input should be 'this'"
            return {
                "content": [{"type": "text", "text": text}],
                "isError": True,
                "structuredContent": data,
            }
        self.received[ns][op] += 1
        hits = self._conversation_search({"namespace": ns, "top_k": 5})["hits"]
        turns = [{"ref": h["ref"], "said": h["content"]} for h in hits]
        found: dict[str, Any] = {"conversations": {"results": turns}, "retrieval_confidence": 1.0}
        if op == "search.query":
            found["memory"] = {"results": [], "namespaces_searched": [ns]}
        return {"content": [{"type": "text", "text": "found"}], "structuredContent": found}

    # ------------------------------------------------------------ Anthropic

    def _anthropic(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.anthropic_headers.append(dict(request.headers))
        if request.url.path.endswith("/count_tokens"):
            self.log.append(("anthropic.count_tokens", body))
            if self.refuse_tool_references and "tool_reference" in json.dumps(body):
                error = {"type": "invalid_request_error", "message": "unknown block type"}
                return httpx.Response(400, json={"type": "error", "error": error})
            return httpx.Response(200, json={"input_tokens": 1500})
        self.log.append(("anthropic.messages", body))
        usage = {"input_tokens": 2000, "output_tokens": 40}
        if "tools" not in body:  # a judge or the full-history reader
            prompt = str(body["messages"][0]["content"])
            text = ("yes" if "RIGHT" in prompt else "no") if JUDGE_MARK in prompt else "RIGHT"
            if "RUBRIC CRITERION" in prompt:  # BEAM's rubric judge
                text = json.dumps({"score": 1.0 if "RIGHT" in prompt else 0.0})
            elif "REFERENCE:" in prompt:  # BEAM's event-order alignment
                text = '{"order": [1, 2], "extra": 0}'
            return _reply([{"type": "text", "text": text}], usage)
        names = {t["name"] for t in body["tools"]}
        if TOOL_SEARCH in names:
            return _shipped_turn(body, usage)
        if len(body["messages"]) == 1:
            uses = [
                {"type": "tool_use", "id": f"u{i}", "name": name, "input": {"query": "tea"}}
                for i, name in enumerate(sorted(names & {MEMORY_SEARCH, CONVERSATION_SEARCH}))
            ]
            return _reply(uses, usage, stop="tool_use")
        arm = "extracted" if names == {MEMORY_SEARCH} else "other"
        answer = "MISS" if arm in self.wrong_arms else "RIGHT: tea"
        return _reply([{"type": "text", "text": answer}], usage)


def _shipped_turn(body: dict[str, Any], usage: dict[str, int]) -> httpx.Response:
    """A shipped arm's agent: tool search for `loom_search`, one search, then the answer."""
    prefix = claude_code()["tool_prefix"]
    asked = sum(1 for m in body["messages"] if m["role"] == "assistant")
    if asked == 0:
        use = {"name": TOOL_SEARCH, "input": {"query": "select:loom_search"}}
    elif asked == 1:
        use = {"name": f"{prefix}loom_search", "input": {"query": "tea"}}
    else:
        return _reply([{"type": "text", "text": "RIGHT: tea"}], usage)
    return _reply([{"type": "tool_use", "id": f"s{asked}", **use}], usage, stop="tool_use")


def _reply(
    content: list[dict[str, Any]], usage: dict[str, int], stop: str = "end_turn"
) -> httpx.Response:
    return httpx.Response(200, json={"content": content, "stop_reason": stop, "usage": usage})
