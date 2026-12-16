// A place's rules for its documents (Agent drafts, protected prefixes) and a document's
// protection. A namespace's rules go through `namespace.register` with its stored
// owner (`reregisterNamespace`); a collection's through `collection.document_rules_set`.
// Not re-exported by `api.ts`: only the Library and the settings dialogs read it.
import { getNamespace, post } from "../api";
import type { DocumentReview, DocumentRulesOut, Identity, RequestOpts } from "../api";

/** The rule fields a call sets; an absent field keeps the stored value. */
export interface DocumentRulesPatch {
  document_review?: DocumentReview;
  /** The whole list, replacing the stored one. */
  protected_prefixes?: string[];
  document_auto_anchors?: boolean;
  /** A repository's id, owner/name or URL; "" clears it. */
  document_repo?: string;
}

/** A place's rules as stored now (`namespace.get`), null when it holds none. A change of
 *  the prefixes reads them just before it is sent: the list it sends replaces the stored
 *  one, so one built on an older read drops a prefix set since. */
export async function storedDocumentRules(
  org: string,
  namespace: string,
  opts: RequestOpts = {},
): Promise<DocumentRulesOut | null> {
  return (await getNamespace({ org, namespace }, opts))?.document_rules ?? null;
}

/** `held`'s prefixes followed by those of `add` it lacks; null when it lacks none. */
export function prefixesWith(held: DocumentRulesOut | null | undefined, add: readonly string[]): string[] | null {
  const own = held?.protected_prefixes.map((p) => p.prefix) ?? [];
  const missing = add.filter((p) => !own.includes(p));
  return missing.length ? [...own, ...missing] : null;
}

/** One change a person makes to a place's protected prefixes. */
export type PrefixEdit = { add: string } | { remove: string };

/** The whole list `edit` leaves of `held`'s prefixes; null when it changes nothing. */
export function prefixesAfter(held: DocumentRulesOut | null | undefined, edit: PrefixEdit): string[] | null {
  if ("add" in edit) return prefixesWith(held, [edit.add]);
  const own = held?.protected_prefixes.map((p) => p.prefix) ?? [];
  return own.includes(edit.remove) ? own.filter((p) => p !== edit.remove) : null;
}

export interface CollectionRulesResult {
  namespace: string;
  rules: DocumentRulesOut;
  /** The collections inside it, at any depth, that lack a rule the call set. */
  children_without: string[];
  /** A server a release behind answers 404 for the op; this names a field it did not know. */
  ignored_args?: string[];
}

/** Set a collection's document rules (a person who administers it). */
export async function setCollectionDocumentRules(
  org: string,
  namespace: string,
  patch: DocumentRulesPatch,
): Promise<CollectionRulesResult> {
  return post("/v1/collection.document_rules_set", { ...patch, org, namespace, client_channel: "dashboard" });
}

export interface ProtectionResult {
  protected: boolean;
  protected_by: string;
  protected_at: string | null;
  ignored_args?: string[];
}

/** Protect a document, or remove its protection (a person; removal by its setter or an
 *  admin of its namespace). */
export async function setDocumentProtection(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  on: boolean,
): Promise<ProtectionResult> {
  return post("/v1/knowledge.update_metadata", {
    org: id.org,
    namespace: id.namespace,
    source_uri: sourceUri,
    protected: on,
    client_channel: "dashboard",
  });
}

/** Whether the rules protect a prefix. */
export function holdsPrefixes(rules: DocumentRulesOut | null | undefined): boolean {
  return (rules?.protected_prefixes.length ?? 0) > 0;
}

/** Whether the rules hold agents' edits as drafts: every stored word but `off`. */
export function holdsDrafts(rules: DocumentRulesOut | null | undefined): boolean {
  return !!rules && rules.document_review !== "off";
}
