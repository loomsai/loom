"""Loom as LangChain retrievers.

``LoomKnowledgeRetriever`` searches the documents in a Loom namespace
(``knowledge.search``) and ``LoomMemoryRetriever`` its memories
(``memory.search``). Both are LangChain ``BaseRetriever`` subclasses, so they
run anywhere a retriever does: ``invoke`` / ``ainvoke``, a chain, or
``create_retriever_tool`` for an agent.

Usage::

    from loom import Agent, SyncAgent
    from loom.integrations.langchain import LoomKnowledgeRetriever

    with SyncAgent(org="acme", namespace="support") as agent:
        docs = LoomKnowledgeRetriever(agent=agent).invoke("refund policy for annual plans")

    async with Agent(org="acme", namespace="support") as agent:
        docs = await LoomKnowledgeRetriever(agent=agent).ainvoke("refund policy")

Pass a ``SyncAgent`` for ``invoke`` and an ``Agent`` for ``ainvoke``; a
``SyncAgent`` also serves ``ainvoke``, from a worker thread. Identity and
isolation come from the agent: the retriever reads only what its token may
read. Install with ``pip install 'clickhouse-loom[langchain]'``.
"""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from contextlib import AbstractContextManager
from typing import Any, ClassVar, Literal

try:
    from langchain_core.callbacks import (
        AsyncCallbackManagerForRetrieverRun,
        CallbackManagerForRetrieverRun,
    )
    from langchain_core.documents import Document
    from langchain_core.retrievers import BaseRetriever
    from pydantic import PrivateAttr
except ImportError as e:  # the framework is an optional extra
    raise ImportError(
        "loom.integrations.langchain needs langchain-core: pip install 'clickhouse-loom[langchain]'"
    ) from e

from loom.integrations._session_protection import _CallbackProtection
from loom.integrations._stale_signal import stale_signal
from loom.session_protection import automatic_roots
from loom.sync import SyncAgent


class _LoomRetriever(BaseRetriever):
    agent: Any
    """A ``loom.Agent`` (for ``ainvoke``) or a ``loom.SyncAgent`` (for both)."""
    k: int = 4
    """Documents per query."""
    search_tags: list[str] | None = None
    """Only rows carrying at least one of these Loom tags. (``tags`` is
    LangChain's callback tags field.)"""

    client_name: ClassVar[str]  # the agent's client the search runs on
    _protection: _CallbackProtection = PrivateAttr()

    def model_post_init(self, context: Any, /) -> None:
        super().model_post_init(context)
        bound = getattr(getattr(self.agent, "transport", None), "session_protection", None)
        self._protection = _CallbackProtection(bound)

    def _callback_scope(self) -> AbstractContextManager[None]:
        bound = getattr(getattr(self.agent, "transport", None), "session_protection", None)
        if automatic_roots():
            return self._protection.automatic(bound)
        return self._protection.observing(bound)

    @abstractmethod
    def _call_kwargs(self) -> dict[str, Any]: ...

    @abstractmethod
    def _documents(self, result: Any) -> list[Document]: ...

    def _sync_search(self, query: str) -> list[Document]:
        client = getattr(self.agent, self.client_name)
        return self._documents(client.search(query, **self._call_kwargs()))

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> list[Document]:
        if not isinstance(self.agent, SyncAgent):
            raise TypeError(
                f"{type(self).__name__}.invoke needs a loom.SyncAgent; "
                "with a loom.Agent, call ainvoke"
            )
        with self._callback_scope():
            return self._sync_search(query)

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> list[Document]:
        with self._callback_scope():
            if isinstance(self.agent, SyncAgent):
                # A SyncAgent blocks; its own loop thread serves the call.
                return await asyncio.to_thread(self._sync_search, query)
            client = getattr(self.agent, self.client_name)
            return self._documents(await client.search(query, **self._call_kwargs()))


class LoomKnowledgeRetriever(_LoomRetriever):
    """Document chunks from ``knowledge.search``, one ``Document`` per chunk.

    ``page_content`` is the chunk text; ``metadata`` carries ``source_uri``,
    ``chunk_idx``, ``similarity``, ``section``, ``namespace``, ``tags`` and, when the
    hit carries them, ``code_state``, ``stale_note`` and ``use_guidance``; the
    document id is ``<namespace>/<source_uri>#<chunk_idx>``.
    """

    client_name = "knowledge"
    uri_prefix: list[str] | None = None
    """Only documents whose ``source_uri`` starts with one of these."""
    namespace_scope: Literal["this", "all_mine"] = "this"
    """``this`` searches the agent's namespace; ``all_mine`` adds the caller's
    other namespaces, up to the server's fan-out cap."""
    search_kwargs: dict[str, Any] = {}
    """Further ``knowledge.search`` fields (``search_mode``, ``rerank``, ...)."""

    def _call_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {**self.search_kwargs, "top_k": self.k}
        if self.search_tags:
            kwargs["tags"] = list(self.search_tags)
        if self.uri_prefix:
            kwargs["uri_prefix"] = list(self.uri_prefix)
        # Always sent: the server's own default is `all_mine`.
        kwargs["namespace_scope"] = self.namespace_scope
        return kwargs

    def _documents(self, result: Any) -> list[Document]:
        docs = []
        for hit in result:
            # A hit names its namespace only on a fan-out; otherwise it is the agent's.
            namespace = hit.namespace or self.agent.namespace
            docs.append(
                Document(
                    page_content=hit.content,
                    metadata={
                        "source_uri": hit.source_uri,
                        "chunk_idx": hit.chunk_idx,
                        "similarity": round(float(hit.similarity), 4),
                        "section": hit.section,
                        "namespace": namespace,
                        "tags": list(hit.tags),
                        **stale_signal(hit),
                    },
                    id=f"{namespace}/{hit.source_uri}#{hit.chunk_idx}",
                )
            )
        return docs


class LoomMemoryRetriever(_LoomRetriever):
    """Memories from ``memory.search``, one ``Document`` per memory.

    ``page_content`` is the memory's text; ``metadata`` carries ``namespace``,
    ``memory_key``, ``memory_type``, ``similarity``, ``source`` and, when set,
    ``valid_at``. The documents carry no id: a memory key is unique per agent,
    user and session, and a search reads every agent's memories. When Loom abstains
    (no memory above its calibrated floor) the retriever returns no documents, and
    a memory below the floor in a response that does not abstain is left out,
    unless ``honour_abstain`` is false.
    """

    client_name = "memory"
    memory_type: str | None = None
    """Only memories of this type (``semantic``, ``procedural``, ``preference``, ...)."""
    user_id: str | None = None
    """The end user whose memories to read."""
    session_id: str | None = None
    """Only memories written in this session."""
    run_id: str | None = None
    """Only memories written in this run."""
    agent_id: str | None = None
    """Only this agent's memories."""
    honour_abstain: bool = True
    """Leave out memories below Loom's floor; no documents when Loom abstains."""

    def _call_kwargs(self) -> dict[str, Any]:
        # Unpinned, a large top_k serves excerpts (above 15 by default)
        # and drops each hit's explanation.
        kwargs: dict[str, Any] = {"top_k": self.k, "bodies": "full", "explain": False}
        if self.search_tags:
            kwargs["tags"] = list(self.search_tags)
        for field in ("memory_type", "user_id", "session_id", "run_id", "agent_id"):
            if getattr(self, field):
                kwargs[field] = getattr(self, field)
        return kwargs

    def _documents(self, result: Any) -> list[Document]:
        hits = list(result)
        if self.honour_abstain:
            if result.abstain:
                return []
            # A response that does not abstain can still carry rows below the
            # floor; honouring abstention drops them.
            hits = [hit for hit in hits if not hit.below_threshold]
        # Derived rows may come back above the top_k slice: cut after filtering.
        docs = []
        for hit in hits[: self.k]:
            metadata: dict[str, Any] = {
                # Named on a fan-out (the server's memory_search_default_namespace_scope).
                "namespace": hit.namespace or self.agent.namespace,
                "memory_key": hit.memory_key,
                "memory_type": hit.memory_type,
                "similarity": round(float(hit.similarity), 4),
                "source": hit.source,
            }
            if hit.valid_at:
                metadata["valid_at"] = hit.valid_at
            docs.append(Document(page_content=hit.content_excerpt, metadata=metadata))
        return docs
