"""Validated input for the operator's model setup flow.

These models describe onboarding, not the full set of development providers.
Fake embeddings remain a backend option, never a setup choice.
"""

from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from server.settings.catalog import (
    DEFAULT_LOCAL_EMBEDDING_MODEL,
    LOCAL_EMBEDDING_MODELS,
    is_http_url,
)

ModelName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$",
    ),
]
ProviderName = Literal["openai", "anthropic", "gemini", "compatible"]
ModelJob = Literal[
    "llm_fallback_model",
    "memory_ask_synth_model",
    "memory_ask_synth_model_cheap",
    "memory_ask_mid_model",
    "profile_consolidation_model",
    "reflection_distill_model",
    "code_link_revise_model",
    "session_brief_llm_model",
    "code_ask_llm_model",
    "code_search_hyde_model",
    "code_search_concept_expand_model",
    "code_bisect_llm_rerank_model",
    "code_summary_model",
    "code_draft_doc_model",
    "tracker_dupcheck_rerank_model",
    "tracker_dupcheck_judge_model",
    "retrieval_judge_model",
]


class SetupModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


def local_llm_api_root(url: str) -> str:
    """A root the dashboard can display and a client can append a path to."""
    root = url.strip().rstrip("/")
    if not is_http_url(root) or urlsplit(root).username is not None or "\\" in root or " " in root:
        raise ValueError("Specify an HTTP(S) API root without URL credentials, query or fragment")
    return root


class LLMSetup(SetupModel):
    provider: Literal["openai", "anthropic", "bedrock", "local"]
    model: ModelName
    # Keep hosted configurations readable by replicas that reject unknown fields.
    base_url: str = Field(default="", max_length=2048, exclude_if=lambda value: not value)
    # Omitted jobs inherit the main model or retain their disabled state.
    overrides: dict[ModelJob, ModelName] = Field(default_factory=dict)
    verification_models: list[ModelName] | None = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def validate_provider(self) -> "LLMSetup":
        if self.provider == "local":
            self.base_url = local_llm_api_root(self.base_url)
            # The installer leaves verification off for small local models.
            # A verifier can discard a fact the user wanted to keep.
            if self.verification_models is None:
                self.verification_models = []
        elif self.base_url:
            raise ValueError("An LLM API root requires the local provider")
        return self


class EmbeddingSetup(SetupModel):
    # `local` runs `local` or `local:<alias>` on this server's CPU, with no key.
    provider: Literal["openai", "gemini", "compatible", "bedrock", "local"]
    model: ModelName
    dimensions: int = Field(default=3072, ge=1, le=65535, strict=True)
    base_url: str = Field(default="", max_length=2048)
    send_dimensions: bool = False

    @model_validator(mode="after")
    def validate_endpoint(self) -> "EmbeddingSetup":
        self.base_url = self.base_url.strip().rstrip("/")
        if self.provider == "local":
            name, _, alias = self.model.partition(":")
            if self.model != "local" and (name != "local" or alias not in LOCAL_EMBEDDING_MODELS):
                choices = ", ".join(f"local:{a}" for a in LOCAL_EMBEDDING_MODELS)
                raise ValueError(f"A local embedding model is local or one of {choices}")
            if self.base_url or self.send_dimensions:
                raise ValueError("Custom endpoint options require the compatible provider")
            # A local model emits its own width, as the settings resolve it.
            self.dimensions = LOCAL_EMBEDDING_MODELS[alias or DEFAULT_LOCAL_EMBEDDING_MODEL][1]
            return self
        if self.provider != "compatible":
            if self.provider == "bedrock" and "dimensions" not in self.model_fields_set:
                self.dimensions = 1536
            if self.provider == "bedrock" and self.dimensions not in {256, 512, 1024, 1536}:
                raise ValueError("Cohere Embed v4 dimensions must be 256, 512, 1024 or 1536")
            if self.dimensions > 3072:
                raise ValueError("Built-in embedding providers support at most 3072 dimensions")
            if self.base_url or self.send_dimensions:
                raise ValueError("Custom endpoint options require the compatible provider")
            return self
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "Specify an HTTP(S) API root without URL credentials, query or fragment"
            )
        _ = parsed.port
        return self


class ProviderSetupInput(SetupModel):
    # Omission keeps the startup LLM, including its per-job settings.
    llm: LLMSetup | None = None
    embedding: EmbeddingSetup
    # Omission means retain an existing credential. Never return this field.
    # SecretStr masks repr/JSON; handlers must also sanitize validation errors.
    keys: dict[ProviderName, SecretStr] = Field(default_factory=dict, repr=False, exclude=True)
    # Decimal string: UInt64 row versions exceed JavaScript's safe integer range.
    expected_version: str = Field(default="0", pattern=r"^[0-9]{1,20}$")


class ProviderChangeStatus(SetupModel):
    config_id: str
    state: str
    error_code: str
    progress: dict[str, str | int] = Field(default_factory=dict)


class ProviderSetupStatus(SetupModel):
    version: str
    source: Literal["environment", "dashboard"]
    llm_provider: str
    llm_model: str
    llm_source: Literal["environment", "dashboard"]
    llm_base_url: str = ""
    environment_llm_provider: str
    embedding_provider: str
    embedding_model: str
    embedding_dimensions: int
    embedding_base_url: str = ""
    embedding_send_dimensions: bool = False
    configured_keys: dict[str, bool]
    requires_setup: bool
    llm_overrides: dict[str, str] = Field(default_factory=dict)
    verification_models: list[str] | None = None
    pending: ProviderChangeStatus | None = None
    # Non-empty when this storage refuses an embedding change; the reason to show.
    embedding_change_blocked: str = ""


class ProviderSaveResult(SetupModel):
    config_id: str
    state: Literal["active", "queued"]


class ProviderResetInput(SetupModel):
    expected_version: str = Field(pattern=r"^[0-9]{1,20}$")


class ProviderRetryInput(SetupModel):
    config_id: UUID


class ProviderDiscardInput(SetupModel):
    config_id: UUID


class ProviderCheck(SetupModel):
    role: Literal["llm", "embedding"]
    provider: str
    model: str
    ready: bool
    code: Literal[
        "ready",
        "missing_key",
        "unsupported_provider",
        "endpoint_not_allowed",
        "invalid_credentials",
        "quota_or_rate_limit",
        "model_unavailable",
        "timeout",
        "invalid_output",
        "unsupported_dimensions",
        "gateway_required",
        "provider_error",
    ]
    # Status code or expected/actual width; never upstream text, which may echo secrets.
    detail: str = ""


class ProviderValidation(SetupModel):
    ready: bool
    checks: list[ProviderCheck]
