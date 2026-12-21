import { getJson, post } from "../api";

export type LlmProvider = "openai" | "anthropic" | "bedrock" | "local";
// `local` runs a model on the server's CPU, with no key.
export const EMBEDDING_PROVIDERS = ["openai", "gemini", "compatible", "bedrock", "local"] as const;
export type EmbeddingProvider = (typeof EMBEDDING_PROVIDERS)[number];
export const isEmbeddingProvider = (p: string): p is EmbeddingProvider =>
  (EMBEDDING_PROVIDERS as readonly string[]).includes(p);
export type ModelProvider = LlmProvider | EmbeddingProvider;
export type ModelKeyProvider = Exclude<ModelProvider, "bedrock" | "local">;

export const MODEL_JOBS = {
  llm_fallback_model: "Fallback model (optional)",
  memory_ask_synth_model: "Memory answers",
  memory_ask_synth_model_cheap: "Low-cost answer tier (optional)",
  memory_ask_mid_model: "Middle answer tier (optional)",
  profile_consolidation_model: "Profile consolidation",
  reflection_distill_model: "Reflection",
  code_link_revise_model: "Code-linked memory checks",
  session_brief_llm_model: "Session briefs",
  code_ask_llm_model: "Code answers",
  code_search_hyde_model: "Code search expansion (optional)",
  code_search_concept_expand_model: "Concept expansion (optional)",
  code_bisect_llm_rerank_model: "Change-history ranking",
  code_summary_model: "Code summaries",
  code_draft_doc_model: "Code document purposes",
  tracker_dupcheck_rerank_model: "Duplicate ranking",
  tracker_dupcheck_judge_model: "Duplicate judging",
  retrieval_judge_model: "Retrieval judging",
} as const;

export interface LlmConfiguration {
  provider: LlmProvider;
  model: string;
  base_url?: string;
  overrides: Partial<Record<keyof typeof MODEL_JOBS, string>>;
  verification_models: string[] | null;
}

export interface ModelConfiguration {
  llm?: LlmConfiguration;
  embedding: {
    provider: EmbeddingProvider;
    model: string;
    dimensions: number;
    base_url?: string;
    send_dimensions?: boolean;
  };
  keys: Partial<Record<ModelKeyProvider, string>>;
  expected_version: string;
}

export interface ModelStatus {
  version: string;
  source: "environment" | "dashboard";
  llm_provider: string;
  llm_model: string;
  llm_source?: "environment" | "dashboard";
  llm_base_url?: string;
  environment_llm_provider?: string;
  embedding_provider: string;
  embedding_model: string;
  embedding_dimensions: number;
  embedding_base_url?: string;
  embedding_send_dimensions?: boolean;
  configured_keys: Partial<Record<ModelProvider, boolean>>;
  requires_setup: boolean;
  llm_overrides: LlmConfiguration["overrides"];
  verification_models: string[] | null;
  pending?: { config_id: string; state: string; error_code: string; progress: Record<string, string | number> } | null;
  embedding_change_blocked?: string;
}

export interface ModelValidation {
  ready: boolean;
  checks: {
    role: "llm" | "embedding";
    provider: string;
    model: string;
    ready: boolean;
    code: string;
    detail?: string;
  }[];
}

export interface ModelSaveResult {
  config_id: string;
  state: string;
}

export const getModelStatus = (signal?: AbortSignal) => getJson<ModelStatus>("/v1/admin/models", { signal });
export const validateModelConfiguration = (body: ModelConfiguration) =>
  post<ModelValidation>("/v1/admin/models/validate", body);
export const saveModelConfiguration = (body: ModelConfiguration) => post<ModelSaveResult>("/v1/admin/models", body);
export const resetModelConfiguration = (expected_version: string) =>
  post<ModelSaveResult>("/v1/admin/models/reset", { expected_version });
export const retryModelConfiguration = (config_id: string) =>
  post<ModelSaveResult>("/v1/admin/models/retry", { config_id });
export const discardModelConfiguration = (config_id: string) =>
  post<ModelSaveResult>("/v1/admin/models/discard", { config_id });
