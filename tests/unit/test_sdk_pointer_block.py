"""The pointer block of the Python SDK (`agent.code.pointer_block`, `loom pointers`):
the block the coding-agent plugins' prompt hook builds, from one `code.search` that
makes no text-generation call.

`integrations/claude-code-plugin/tests/fixtures/pointer-block.json` is the rule: the
plugin's tests and the TypeScript SDK's run the same cases, so the three send the same
query and build the same block for the same prompt and answer. Every request names no
reranker and no model-backed leg.

The deployment tests run the SDK against the registered `code.search` op over a tiny
index held in memory: the op's own models, routes, legs, calibration and page. The
index's rows are the chunk table's; its lexical read counts query tokens and its vector
read is a cosine on the deployment's default embedder.
"""

from __future__ import annotations

import functools
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, cli, pointers
from loom.errors import LoomError

from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.unit.llm_fake import ScriptedLLM

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "integrations/claude-code-plugin/tests/fixtures"
SHARED = json.loads((FIXTURES / "pointer-block.json").read_text())
# What the SDK sends: the hook's fields, with no reranker and no model-backed leg.
SENT = SHARED["request"]

ISSUE = (
    "Uploads fail permanently after one bucket timeout\n\n"
    "When the bucket times out once, the upload is not retried: retry_upload gives up "
    "after the first TransientError instead of backing off. Expected: three attempts "
    "with exponential backoff between them."
)
OTHER_REPOSITORY_ISSUE = (
    "The dashboard chart legend overlaps the axis labels on narrow screens\n\n"
    "On a phone the legend of the weekly spending chart covers the axis labels. "
    "Expected: the legend wraps below the chart."
)


def _text(case: dict[str, Any]) -> str:
    unit, times = case.get("pad", ("", 0))
    return case["prompt"] + unit * times + case.get("tail", "")


def _reply(case: dict[str, Any]) -> dict[str, Any] | None:
    reply = case["reply"]
    if reply and isinstance(reply.get("results"), str):
        return {**reply, "results": SHARED["results"][reply["results"]]}
    return reply


def _case(name: str) -> dict[str, Any]:
    return next(case for case in SHARED["cases"] if case["name"] == name)


# ---------------------------------------------------------------- the shared rule


def test_the_shared_cases_cover_the_rule() -> None:
    cases = SHARED["cases"]
    assert len(cases) > 50
    assert sum(case["query"] is None for case in cases) >= 10
    assert sum(bool(case["block"]) for case in cases) >= 30


@pytest.mark.parametrize("case", SHARED["cases"], ids=lambda case: case["name"])
def test_a_shared_case_gives_the_hooks_request_and_block(case: dict[str, Any]) -> None:
    prompt = _text(case)
    top_k = case.get("top_k", SHARED["request"]["top_k"])
    request = pointers.search_request(prompt, top_k=top_k)
    if case["query"] is None:
        assert request is None
        return
    assert request == {**SENT, "query": case["query"], "top_k": top_k}
    assert len(request["query"]) <= pointers.QUERY_MAX_CHARS
    assert pointers.block_for(prompt, request, _reply(case)) == case["block"]


def test_a_query_is_read_for_tests_and_documents_as_the_index_reads_it() -> None:
    intent = json.loads((FIXTURES / "search-intent.json").read_text())
    assert sorted(pointers.TEST_WORDS) == intent["test_words"]
    assert sorted(pointers.DOC_WORDS) == intent["doc_words"]
    assert pointers.LONG_QUERY_LEXEMES == intent["long_query_lexemes"]
    assert pointers.INTENT_HEAD_LEXEMES == intent["intent_head_lexemes"]


def test_the_cut_never_sends_half_a_character() -> None:
    """The hook counts UTF-16 code units; so does the cut here, and it stops before a
    character outside the Basic Multilingual Plane that it would split."""
    request = pointers.search_request("The upload retry gives up. " + "\U0001d49c" * 1200)
    assert request is not None
    query = request["query"]
    assert len(query.encode("utf-16-le")) // 2 == 1999
    assert query.endswith("\U0001d49c")


def test_a_count_outside_one_to_five_is_refused() -> None:
    for top_k in (0, 6):
        with pytest.raises(ValueError, match="top_k"):
            pointers.search_request(ISSUE, top_k=top_k)


# ---------------------------------------------------------------- the method on a wire


class _Wire:
    """A server that answers every `code.search` with one reply and keeps the bodies."""

    def __init__(self, reply: Any, status: int = 200) -> None:
        self.reply = reply
        self.status = status
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/code.search"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(self.status, json=self.reply)


def _wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: _Wire) -> _Wire:
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _bot() -> Agent:
    return Agent("example-org", "pipeline-home", "issue-pointers", auto_run=False)


async def test_the_method_sends_the_shared_request_to_the_named_code_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    case = _case("an issue is searched whole and gets its places to edit")
    wire = _wired(monkeypatch, tmp_path, _Wire(_reply(case)))
    async with _bot() as bot:
        block = await bot.code.pointer_block(case["prompt"], namespace="code-uploads")
    assert block == case["block"]
    assert wire.bodies == [
        {
            "org": "example-org",
            "namespace": "code-uploads",
            **SENT,
            "query": case["query"],
        }
    ]


async def test_the_method_writes_the_checkout_prefix_and_lists_as_many_as_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    case = _case("the caller's count lists up to five")
    wire = _wired(monkeypatch, tmp_path, _Wire(_reply(case)))
    async with _bot() as bot:
        block = await bot.code.pointer_block(
            case["prompt"], namespace="code-uploads", top_k=5, checkout_prefix="repo/", org="acme"
        )
    assert block == case["block"].replace("\n- ", "\n- repo/")
    assert block.count("\n- repo/") == 5
    assert wire.bodies[0]["top_k"] == 5 and wire.bodies[0]["org"] == "acme"


async def test_the_method_sends_nothing_for_a_prompt_the_hook_does_not_search_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire({}))
    async with _bot() as bot:
        for prompt in ("continue", "/compact", "Where is retry_upload defined?"):
            assert await bot.code.pointer_block(prompt, namespace="code-uploads") == ""
    assert wire.bodies == []


async def test_the_method_raises_a_refused_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    refusal = {"detail": {"code": "FORBIDDEN", "message": "no viewer grant on code-uploads"}}
    wire = _wired(monkeypatch, tmp_path, _Wire(refusal, status=403))
    async with _bot() as bot:
        with pytest.raises(LoomError):
            await bot.code.pointer_block(ISSUE, namespace="code-uploads")
    assert len(wire.bodies) == 1


# ---------------------------------------------------------------- the command


def _run_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str, *args: str
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    code = cli.main(["pointers", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_prints_the_block_for_the_prompt_on_standard_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _case("an issue is searched whole and gets its places to edit")
    wire = _wired(monkeypatch, tmp_path, _Wire(_reply(case)))
    code, out, err = _run_command(
        monkeypatch, capsys, case["prompt"], "--namespace", "code-uploads", "--org", "acme"
    )
    assert (code, out, err) == (0, case["block"] + "\n", "")
    assert wire.bodies[0]["namespace"] == "code-uploads" and wire.bodies[0]["org"] == "acme"
    assert wire.bodies[0]["query"] == case["query"]
    assert {wire.bodies[0][k] for k in ("rerank", "llm_legs")} == {"none"}
    code, out, _ = _run_command(
        monkeypatch,
        capsys,
        case["prompt"],
        "--namespace",
        "code-uploads",
        "--top-k",
        "1",
        "--checkout-prefix",
        "repo/",
    )
    assert code == 0 and out.split("\n")[1:] == [
        "- repo/src/uploads/retry.py:6-15 uploads.retry::retry_upload",
        "",
    ]
    assert wire.bodies[1]["top_k"] == 1


@pytest.mark.parametrize(
    "name",
    [
        "a medium-risk answer sends nothing",
        "an abstaining answer sends nothing",
        "an accepted answer with no place sends nothing",
        "a short prompt sends nothing",
        "where a named definition is: the plugin answers with the definition, not a block",
    ],
)
def test_the_command_prints_nothing_when_no_block_clears_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    case = _case(name)
    wire = _wired(monkeypatch, tmp_path, _Wire(_reply(case) if case["query"] else {}))
    result = _run_command(monkeypatch, capsys, _text(case), "--namespace", "code-uploads")
    assert result == (0, "", "")
    assert len(wire.bodies) == (1 if case["query"] else 0)


def test_a_query_that_redacts_to_nothing_sends_no_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unterminated private-key block in a prompt longer than the head scan reaches
    leaves no text to search with, and the server refuses an empty query."""
    prompt = (
        "The upload retry gives up after one timeout. -----BEGIN EXAMPLE PRIVATE KEY-----\n"
        + "A" * 200_000
    )
    assert pointers.search_request(prompt) is None
    wire = _wired(monkeypatch, tmp_path, _Wire({}))
    result = _run_command(monkeypatch, capsys, prompt, "--namespace", "code-uploads")
    assert result == (0, "", "")
    assert wire.bodies == []


@pytest.mark.parametrize("status", [403, 404])
def test_the_command_prints_nothing_and_says_why_when_no_index_is_readable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    refusal = {"detail": {"code": "REFUSED", "message": "code-uploads is not readable"}}
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=status))
    code, out, err = _run_command(monkeypatch, capsys, ISSUE, "--namespace", "code-uploads")
    assert (code, out) == (1, "")
    assert err.startswith("loom pointers: ")
    assert "private-pipeline-bearer" not in err


def test_the_command_needs_a_namespace_and_its_help_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire({}))
    for args in (["pointers"], ["pointers", "--namespace", "code-uploads", "--top-k", "6"]):
        with pytest.raises(SystemExit) as refused:
            cli.main(args)
        assert refused.value.code == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as asked:
        cli.main(["pointers", "--help"])
    assert asked.value.code == 0
    shown = capsys.readouterr().out
    assert "2,000 characters" in shown and "[redacted]" in shown
    assert wire.bodies == []


def test_the_server_command_lists_it() -> None:
    from server.cli.login import SDK_COMMANDS

    assert set(SDK_COMMANDS) == set(cli.COMMANDS)


# ---------------------------------------------------------------- on a deployment


def _chunk(path: str, start: int, end: int, kind: str, scope: str, content: str) -> dict[str, Any]:
    return {
        "chunk_id": f"{path}:{start}",
        "path": path,
        "start_line": start,
        "end_line": end,
        "kind": kind,
        "scope": scope,
        "content": content,
        "symbol_ids": [],
        "context_description": "",
    }


_CHUNKS = [
    _chunk(
        "src/uploads/retry.py",
        1,
        3,
        "file_header",
        "",
        "import time\n\nfrom uploads.client import Client, TransientError\n",
    ),
    _chunk(
        "src/uploads/retry.py",
        6,
        15,
        "function",
        "uploads.retry::retry_upload",
        "def retry_upload(client, key, body, attempts=3):\n"
        '    """Send one object, retrying a transient upload failure with exponential '
        'backoff."""\n'
        "    policy = BackoffPolicy(attempts)\n"
        "    for delay in policy.delays():\n"
        "        try:\n"
        "            return client.put(key, body)\n"
        "        except TransientError:\n"
        "            time.sleep(delay)\n"
        "    raise UploadFailed(key)\n",
    ),
    _chunk(
        "src/uploads/retry.py",
        18,
        22,
        "class_skeleton",
        "uploads.retry::BackoffPolicy",
        "class BackoffPolicy:\n"
        '    """The delays between the attempts of one upload: exponential, capped."""\n\n'
        "    def delays(self): ...\n",
    ),
    _chunk(
        "src/uploads/client.py",
        20,
        23,
        "function",
        "uploads.client::Client::put",
        "def put(self, key, body):\n"
        '    """Send one object to the bucket; raises TransientError when the bucket times '
        'out."""\n'
        "    return self._session.put(self._url(key), data=body, timeout=self.timeout)\n",
    ),
    _chunk(
        "tests/test_retry.py",
        8,
        11,
        "function",
        "tests.test_retry::test_retry_upload_backs_off",
        "def test_retry_upload_backs_off(fake_client):\n"
        "    fake_client.fail_times(2)\n"
        '    assert retry_upload(fake_client, "k", b"x") == "ok"\n',
    ),
    _chunk(
        "docs/uploads.md",
        1,
        3,
        "other",
        "",
        "# Uploads\n\nA failed upload is retried with exponential backoff. Configure the "
        "attempts in settings.\n",
    ),
]


class CountingEmbedder(FakeNGramEmbedder):
    """The deployment's default embedder, recording each text it is asked to embed."""

    def __init__(self) -> None:
        super().__init__(dim=256)
        self.calls: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        return await super().embed(text)


class TinyIndex:
    """The reads `code.search` makes of the chunk table, over `_CHUNKS`."""

    def __init__(self, embedder: FakeNGramEmbedder) -> None:
        self._vectors = {c["chunk_id"]: embedder._embed_raw(c["content"]) for c in _CHUNKS}

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        text = [c["content"].lower() for c in _CHUNKS]
        return {t: sum(t in c for c in text) for t in tokens}, len(_CHUNKS), 40.0

    async def lexical_search_chunks(
        self, org: str, ns: str, model: str, tokens: list[str], idfs: list[float], **kw: Any
    ) -> list[dict[str, Any]]:
        scored = [
            (
                sum(idf for t, idf in zip(tokens, idfs, strict=True) if t in c["content"].lower()),
                c,
            )
            for c in _CHUNKS
        ]
        hits = sorted((s for s in scored if s[0] > 0), key=lambda s: -s[0])
        return [{**c, "lex_score": score} for score, c in hits]

    async def vector_search_chunks(
        self, org: str, ns: str, model: str, vec: list[float], **kw: Any
    ) -> list[dict[str, Any]]:
        rows = [
            {
                **c,
                "distance": 1.0
                - sum(a * b for a, b in zip(vec, self._vectors[c["chunk_id"]], strict=True)),
            }
            for c in _CHUNKS
        ]
        return sorted(rows, key=lambda r: r["distance"])

    async def symbols_fuzzy(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def symbols_named(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def definition_chunks(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def unit_signals(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return {}


class Deployment:
    """What the test reads back: the model client's calls, the embedder's, and the
    bodies and answers of the op."""

    def __init__(self) -> None:
        self.llm = ScriptedLLM(
            ["uploads.retry retry_upload retries a failed upload with exponential backoff"],
            repeat_last=True,
        )
        self.embedder = CountingEmbedder()
        self.requests: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []


def serve_deployment(monkeypatch: pytest.MonkeyPatch) -> Deployment:
    """A server that holds the tiny index and has every model-backed stage of
    `code.search` configured: a hypothetical-answer model, a concept-expansion model
    and an LLM reranker, each for every kind of question. Its model client and its
    embedder count their calls."""
    import server.llm.client as llm_client
    import server.operations  # noqa: F401 — handlers import wire models lazily
    from server.code.app.search import handler
    from server.embedding import embedder as embedding
    from server.operations.registry import OPERATIONS_BY_NAME

    served = Deployment()
    for name, value in {
        "code_intel_enabled": True,
        # the index features the fixture does not hold
        "code_trace_log_enabled": False,
        "code_search_memo_enabled": False,
        "code_search_cursor_enabled": False,
        "code_fusion_signals": False,
        "code_search_card_leg": False,
        "code_search_pr_leg": "off",
        "code_search_history_route": "off",
        "code_search_vector_model_default": "",
        # the model-backed stages a deployment can turn on
        "code_search_hyde_model": "hyde-model",
        "code_search_hyde_kinds": "any",
        "code_search_concept_expand_model": "concept-model",
        "code_search_concept_expand_kinds": "any",
        "code_search_rerank_default": "builtin:openai",
        "code_search_rerank_kinds": "any",
        "reads_llm_free": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    index = TinyIndex(served.embedder)
    monkeypatch.setattr(handler, "CodeRepo", lambda: index)

    async def as_of(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"commit": "c" * 40, "stale": False}

    async def uncalibrated(org: str, ns: str) -> tuple[float, float, float]:
        # no calibration row: the scalar fallbacks
        return 0.30, 0.22, 0.62

    monkeypatch.setattr(handler, "index_as_of", as_of)
    monkeypatch.setattr(handler, "resolve_code_thresholds", uncalibrated)
    monkeypatch.setattr(embedding, "get_embedder", lambda: served.embedder)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda *a, **k: served.llm)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda *a, **k: served.llm)

    op = OPERATIONS_BY_NAME["code.search"]

    async def serve(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/code.search"
        body = json.loads(req.content)
        served.requests.append(body)
        out = await op.handler(op.input_model(**body))
        served.answers.append(out.model_dump(mode="json"))
        return httpx.Response(200, json=served.answers[-1])

    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "token")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(serve)),
    )
    return served


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Deployment:
    return serve_deployment(monkeypatch)


async def test_an_issue_gets_the_places_it_is_about(deployment: Deployment) -> None:
    async with _bot() as bot:
        block = await bot.code.pointer_block(ISSUE, namespace="code-uploads", top_k=5)
        first = await bot.code.pointer_block(ISSUE, namespace="code-uploads")
    lead, *entries = block.split("\n")
    assert lead == pointers.LEAD
    # Places to edit: the test and the document the answer holds are left out.
    served = deployment.answers[0]["results"]
    assert len(served) == 5
    assert any(u["path"].startswith("tests/") for u in served)
    assert any(u["path"].startswith("docs/") for u in served)
    assert sorted(entries) == [
        "- src/uploads/client.py:20-23 uploads.client::Client::put",
        "- src/uploads/retry.py:18-22 uploads.retry::BackoffPolicy",
        "- src/uploads/retry.py:6-15 uploads.retry::retry_upload",
    ]
    listed = [entry.split(" ")[1] for entry in entries]
    ranked = [f"{u['path']}:{u['start_line']}-{u['end_line']}" for u in served]
    # The lead rule moves nothing in this answer: the block is in the index's order.
    assert listed == [pointer for pointer in ranked if pointer in listed]
    # Unasked, the answer is three results, and the block lists the places among them.
    assert len(deployment.answers[1]["results"]) == 3
    assert first.split("\n") == [lead, *entries[: len(first.split("\n")) - 1]]
    assert 1 <= len(first.split("\n")) - 1 <= 3


async def test_the_request_is_one_search_and_embeds_once_with_no_generation_call(
    deployment: Deployment,
) -> None:
    """The claim the method and its page make. The deployment has a hypothetical-answer
    model, a concept-expansion model and an LLM reranker configured for every question:
    the request itself turns them off."""
    async with _bot() as bot:
        assert await bot.code.pointer_block(ISSUE, namespace="code-uploads")
    assert len(deployment.requests) == 1
    sent = deployment.requests[0]
    request = pointers.search_request(ISSUE)
    assert request is not None
    assert sent == {"org": "example-org", "namespace": "code-uploads", **request}
    assert not sent.get("expand")
    assert deployment.llm.calls == []
    assert deployment.embedder.calls == [request["query"]]
    answer = deployment.answers[0]
    assert answer["route"] == "hybrid"
    work = answer["retrieval_work"]
    assert work["embedding_calls"] == 1
    assert not {
        "hyde_queries",
        "llm_query_expand_calls",
        "rerank_default",
        "inline_rerank_used",
    } & set(work)
    # pointers only, inside the request's budget
    assert all(u["body"] == "" for u in answer["results"])
    assert answer["tokens_returned"] <= sent["token_budget"]


@pytest.mark.parametrize(
    ("dropped", "stage"), [("llm_legs", "hyde_queries"), ("rerank", "rerank_default")]
)
async def test_without_either_field_the_same_deployment_calls_its_model(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, dropped: str, stage: str
) -> None:
    """The control: the count above is the request's doing, not the fixture's."""
    whole = pointers.search_request

    def without(
        prompt: str, *, top_k: int = 3, server_defaults: bool = False
    ) -> dict[str, Any] | None:
        body = whole(prompt, top_k=top_k, server_defaults=server_defaults)
        assert body is not None
        del body[dropped]
        return body

    monkeypatch.setattr("loom.code.search_request", without)
    async with _bot() as bot:
        await bot.code.pointer_block(ISSUE, namespace="code-uploads")
    assert deployment.llm.calls
    assert deployment.answers[0]["retrieval_work"][stage] == 1


async def test_with_server_defaults_the_request_names_neither_field_and_the_deployment_runs_its_models(
    deployment: Deployment,
) -> None:
    """The argument's cost on the same deployment: the hypothetical-answer leg, the
    concept expansion and the reranker each call the model, and the leg's passage is
    embedded beside the query."""
    assert pointers.search_request(ISSUE, server_defaults=True) == {
        k: v
        for k, v in (pointers.search_request(ISSUE) or {}).items()
        if k not in ("rerank", "llm_legs")
    }
    async with _bot() as bot:
        assert await bot.code.pointer_block(ISSUE, namespace="code-uploads", server_defaults=True)
    sent = deployment.requests[0]
    assert "rerank" not in sent and "llm_legs" not in sent
    assert len(deployment.llm.calls) == 3
    assert len(deployment.embedder.calls) == 2
    work = deployment.answers[0]["retrieval_work"]
    assert work["hyde_queries"] == 1
    assert work["rerank_default"] == 1


async def test_an_issue_about_another_repository_gets_no_block(deployment: Deployment) -> None:
    async with _bot() as bot:
        block = await bot.code.pointer_block(OTHER_REPOSITORY_ISSUE, namespace="code-uploads")
    answer = deployment.answers[0]
    assert answer["results"] and not answer["abstain"]
    assert answer["retrieval_risk"] == "high"
    assert block == ""


def test_the_command_prints_the_block_a_deployment_serves(
    deployment: Deployment,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = _run_command(
        monkeypatch, capsys, ISSUE, "--namespace", "code-uploads", "--org", "example-org"
    )
    assert code == 0 and err == ""
    assert out.startswith(pointers.LEAD + "\n- src/uploads/")
    assert deployment.llm.calls == []
    code, out, err = _run_command(
        monkeypatch, capsys, OTHER_REPOSITORY_ISSUE, "--namespace", "code-uploads"
    )
    assert (code, out, err) == (0, "", "")
    assert len(deployment.requests) == 2
