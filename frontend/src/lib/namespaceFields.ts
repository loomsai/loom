import type { NamespaceRegisterFields } from "../api";
import { docsText } from "./docsText";

/** The label of each namespace setting's control in the settings dialog, by its
 *  `namespace.register` field: the control shows it, and a save that an older server
 *  answered without the field names the field by it. */
export const NAMESPACE_FIELD_LABELS = {
  description: "Description",
  captured_conflict_policy: "Captured-memory conflicts",
  captured_conflict_confidence: "Minimum confidence",
  visibility: "Visibility",
  daily_cost_cap_usd: "Daily cost cap (USD)",
  daily_user_cost_cap_usd: "Daily cap per user (USD)",
  budget_alert_inbox: "Budget warning inbox",
  join_policy: "How people join",
  requires_approval: "Require approval for viewer (read-only) joins too",
  capture_generation_io: "Record what I search and what I store, for debugging",
  proposal_policy: "Proposals",
  coverage_sweep: "Coverage sweep",
  user_corrections: "User corrections",
  curator_mode: "Curator",
  document_review: docsText("ui.review.agent_drafts"),
  protected_prefixes: docsText("ui.review.prefixes"),
} as const satisfies Partial<Record<keyof NamespaceRegisterFields, string>>;
