import type { ConnectionKind } from "../api/connections";

/** Each provider a person connects their own account to, by name. */
export const PROVIDER_LABELS: Record<ConnectionKind, string> = {
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};
