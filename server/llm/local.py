"""A chat-completions server the operator runs (Ollama, llama.cpp's server, vLLM).

The request and reply are OpenAI's chat-completions shape, so this is the OpenAI client
speaking chat completions to `LOOM_LOCAL_LLM_BASE_URL`, sending no key. Off the inference
gateway its calls cost nothing in the cost ledger, priced as `local` whatever the model;
behind it they are the served model's, which a gateway may bill.
"""

from __future__ import annotations

import httpx

from server.clients._http import KEY_HEADERS
from server.llm import gateway
from server.llm.chat_completions import ChatCompletions
from server.llm.openai import OpenAILLMClient, Wire
from server.observability.cost_accumulator import LOCAL_MODEL_PRICE
from server.settings import settings
from server.settings.catalog import url_host


def is_free_local_server() -> bool:
    """Whether a `local` call goes to a server the operator runs for nothing: Loom sends
    it no credential (no workload token, no userinfo in LOOM_LOCAL_LLM_BASE_URL, which
    httpx would send as Basic auth), names no customer for a gateway to meter by
    (LOOM_INFERENCE_CUSTOMER_HEADER), and LOOM_INFERENCE_GATEWAY_HOSTS does not list its
    host. A Chat-Completions-only gateway reached through `local` bills per token. A
    credential added outside Loom (mesh mTLS, an egress proxy that injects a key) is the
    operator's to declare, with LOOM_ASSISTANT_PRICE_MODEL."""
    try:
        url = httpx.URL(settings.local_llm_base_url)
    except httpx.InvalidURL:
        return False
    return (
        not gateway.keyless()
        and not url.userinfo
        and not settings.inference_customer_header
        and url_host(settings.local_llm_base_url) not in settings.gateway_hosts()
    )


def is_free_local_request(request: httpx.Request) -> bool:
    """Whether `request` is a call to the free local model: while `is_free_local_server`
    holds, it goes to the Chat Completions path under LOOM_LOCAL_LLM_BASE_URL (scheme,
    host, port and path) and carries no credential, in a header or as userinfo. A keyed
    call to that address is another provider's on a shared router, and an embeddings call
    there reports no usage to settle a $0 reservation. Keyed on the request, never on the
    model its body names."""
    if not is_free_local_server():
        return False
    url, base = request.url, httpx.URL(settings.local_llm_base_url)
    if url.userinfo or any(name in request.headers for name in ("authorization", *KEY_HEADERS)):
        return False
    # rstrip: the model client follows a trailing-slash redirect, and that hop is this call.
    return (url.scheme, url_host(str(url)), url.port, url.path.rstrip("/")) == (
        base.scheme,
        url_host(settings.local_llm_base_url),
        base.port,
        base.path.rstrip("/") + "/chat/completions",
    )


class LocalLLMClient(OpenAILLMClient):
    provider = "local"
    _source = "local:chat"
    # Ollama ignores max_completion_tokens without refusing it, so the cap goes as
    # max_tokens, which every chat-completions server reads.
    _wire: Wire = ChatCompletions(cap_name="max_tokens")
    _needs_key = False

    @property
    def _price_model(self) -> str:
        return LOCAL_MODEL_PRICE if is_free_local_server() else super()._price_model

    def _root(self) -> str:
        return settings.local_llm_base_url

    async def _headers(self, url: str) -> dict[str, str]:
        # No key of its own: behind an inference gateway the workload's token, which
        # also refuses a host off the gateway; otherwise no bearer at all.
        bearer = await gateway.bearer("", url)
        return {"Authorization": f"Bearer {bearer}"} if bearer else {}
