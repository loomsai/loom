// The speaker erasure client: where one person's words are in meetings and chats, and what
// an erasure of them would change. Imported by path, so it loads with the Erasures tab and
// not at boot. Types mirror `server/erasure/api/models_speaker.py`.
import { post } from "../api";

export type MatchBasis = "email" | "slack_id" | "name_only";

export type UncheckedReason =
  | "no_participant_emails"
  | "no_participants_stored"
  | "slack_email_scope_missing"
  | "slack_unreachable"
  | "names_only"
  | "mirrored_source";

export interface SpeakerIdentifiers {
  emails: string[];
  slack_user_ids: string[];
  speaker_names: string[];
}

/** namespace -> address -> what the field holds for that document. */
export type PerDocument<T> = Record<string, Record<string, T>>;

export interface SpeakerPreviewBody {
  /** Names, or `["*"]` alone for every namespace with meetings or chats (org admins). */
  namespaces: string[];
  identifiers: SpeakerIdentifiers;
  /** The speaker names to erase per document; `[]` leaves the document out, and a document
   *  not named erases every name matched in it. */
  selection?: PerDocument<string[]>;
  /** An earlier answer's `turn_sha256s`, which the answer's `changes` compare with. */
  earlier?: PerDocument<string[]>;
  earlier_revisions?: PerDocument<number>;
}

export interface SpeakerPreviewDocument {
  source_uri: string;
  title: string;
  item_time: string | null;
  item_type: string;
  source_name: string;
  revision: number;
  /** Every label matched. */
  matched_names: string[];
  /** The labels an erasure removes; `[]` when the document is left out. */
  selected_names: string[];
  match_basis: MatchBasis;
  turns: number;
  turn_sha256s: string[];
  participant_only: boolean;
  on_hold: boolean;
  hold_ids: string[];
  /** Restorable until erased; an erasure purges it whole. */
  deleted: boolean;
  deleted_at: string | null;
}

export interface SpeakerUnchecked {
  source_name: string;
  /** null for a mirrored source: its documents are counted for nobody. */
  documents: number | null;
  reason: UncheckedReason;
  hint: string;
}

export interface SpeakerResolved {
  email: string;
  workspace: string;
  member_ids: string[];
}

export interface SpeakerNameSuggestion {
  label: string;
  sources: { name: string; items: number }[];
  sample_turn: string;
}

export interface SpeakerTitle {
  source_uri: string;
  title: string;
  matched_text: string;
  /** false for Slack: Slack owns the channel name. */
  can_retitle: boolean;
  decisions_citing: number;
}

export interface SpeakerQuotingDecision {
  memory_id: string;
  namespace: string;
  memory_key: string;
  outcome: string;
  frozen: boolean;
  frozen_by: string;
  source_uri: string;
}

export interface SpeakerNamingDecision {
  memory_id: string;
  namespace: string;
  outcome: string;
}

export interface SpeakerPreviewNamespace {
  namespace: string;
  documents: SpeakerPreviewDocument[];
  documents_more: number;
  unchecked: SpeakerUnchecked[];
  resolved: SpeakerResolved[];
  name_suggestions: SpeakerNameSuggestion[];
  titles_naming: SpeakerTitle[];
  held: { source_uri: string; hold_ids: string[] }[];
  decisions_quoting: SpeakerQuotingDecision[];
  decisions_naming: SpeakerNamingDecision[];
  /** Decisions quoting the person in namespaces the caller does not administer: counted only. */
  decisions_outside_scope: number;
  mentions: number;
  changes: string[];
}

export interface SpeakerPreview {
  namespaces: SpeakerPreviewNamespace[];
  preview_sha256: string;
  /** Nothing matched and something could not be checked. */
  leads_with_unchecked: boolean;
  as_of: string;
  truncated: boolean;
  /** Left unsearched: past the deadline, or past the 500 namespaces of `["*"]`. */
  unchecked_namespaces: string[];
}

/** The op's `client_timeout_s` of 60 s plus a margin for the network. */
export const SPEAKER_PREVIEW_MS = 90_000;

/** Preview one person's words. Writes nothing but an audit row with the identifiers hashed. */
export function speakerPreview(org: string, body: SpeakerPreviewBody, signal?: AbortSignal): Promise<SpeakerPreview> {
  return post("/v1/erasure.speaker_preview", { org, ...body }, signal);
}
