"""Explicit, uncached target clients. Never consult old serving-vector caches."""

import asyncio
from collections.abc import Awaitable, Callable

from server.core.provider_keys import environment_provider_key
from server.core.token_counter import TokenCounter
from server.embedding.bedrock import BedrockEmbedder
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.gemini import GeminiEmbedder
from server.embedding.local import LocalEmbedder
from server.embedding.openai import OpenAIEmbedder
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.llm import customer
from server.workers.holds import hold_seconds


def _hold_cause(error: BaseException) -> BaseException:
    if not isinstance(error, BaseExceptionGroup):
        return error
    causes = [_hold_cause(child) for child in error.exceptions]
    for cause in causes:
        if isinstance(cause, customer.SwitchUnread):
            return cause
    return max(causes, key=hold_seconds)


class RebuildEmbedder:
    """Raw provider requests, at most eight concurrently, without cache writes. Its token
    count and input limit are those of `counter`, the target embedder `fetch` belongs to.
    `root` is the API root a compatible target posts to, '' for another provider."""

    def __init__(
        self,
        model: str,
        dim: int,
        fetch: Callable[[str], Awaitable[list[float]]],
        counter: TokenCounter,
        *,
        root: str = "",
    ) -> None:
        self.model_name, self.dim, self.fetch, self.root = model, dim, fetch, root
        self._counter = counter

    @property
    def max_input_tokens(self) -> int | None:
        return self._counter.max_input_tokens

    def count_tokens(self, text: str) -> int:
        return self._counter.count_tokens(text)

    async def embed(self, text: str) -> list[float]:
        return await self.fetch(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        semaphore = asyncio.Semaphore(8)

        async def one(text: str) -> list[float]:
            async with semaphore:
                return await self.fetch(text)

        # TaskGroup waits for sibling requests to finish cancellation before an
        # error escapes; no provider request may outlive the coordinator fence.
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(one(text)) for text in texts]
        except* customer.HOLDS as held:
            raise _hold_cause(held) from held
        return [task.result() for task in tasks]


def rebuild_target(
    identity: tuple[str, str, int, str, bool], setup: ProviderSetupInput | None
) -> RebuildEmbedder:
    provider, model, dim, url, send_dimensions = identity
    key = (
        setup.keys[provider].get_secret_value()
        if setup is not None and provider in setup.keys
        else environment_provider_key(provider)
    )
    target: TokenCounter
    root = ""
    if provider == "bedrock":
        target = bedrock = BedrockEmbedder(model=model, dim=dim)
        fetch = bedrock._embed_document_raw
    elif provider == "openai":
        target = openai = OpenAIEmbedder(model=model, dim=dim, api_key=key)
        fetch = openai._embed_one_raw
    elif provider == "gemini":
        target = gemini = GeminiEmbedder(model=model, dim=dim, api_key=key)
        fetch = gemini._embed_one_raw
    elif provider == "compatible":
        # No stated limit: the deployment's names the endpoint it serves from, which a
        # rebuild may be moving away from.
        target = compatible = CompatibleEmbedder(
            model=model, dim=dim, base_url=url, send_dimensions=send_dimensions, api_key=key
        )
        fetch, root = compatible._embed_one_raw, url
    elif provider == "fake":
        target = fake = FakeNGramEmbedder(dim=dim)
        fetch = fake.embed
    elif provider == "local":
        target = local = LocalEmbedder(spec=model)
        fetch = local.embed
    else:
        raise ValueError("Unsupported rebuild provider")
    return RebuildEmbedder(model, dim, fetch, target, root=root)
