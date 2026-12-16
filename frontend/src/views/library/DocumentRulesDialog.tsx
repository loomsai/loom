/** A collection's Document rules dialog, opened from its menu: Agent drafts, the protected
 *  prefixes and the anchor rules, which cover this collection only, the collections inside
 *  it with their rules, and Apply to child collections, which adds the prefixes and Agent
 *  drafts to each child and removes nothing. Mounted per collection and open session; it
 *  reads the collection's rules as it opens. */
import { useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { CollectionEntry, DocumentReview, DocumentRulesOut } from "../../api";
import {
  type DocumentRulesPatch,
  holdsDrafts,
  holdsPrefixes,
  type PrefixEdit,
  prefixesAfter,
  prefixesWith,
  setCollectionDocumentRules,
  storedDocumentRules,
} from "../../api/documentRules";
import { Alert, Loading } from "../../components/ui";
import { type AnchorRulesPatch, NamespaceAnchorSettings } from "../../components/docs/NamespaceAnchorSettings";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { toast } from "../../components/Toast";
import { AgentDraftsControl, ProtectedPrefixesControl, rulesLockedReason } from "../../flows/DocumentRulesControls";
import { invalidateSharedCollections } from "../../lib/collectionPlaces";
import { collectionsBelow, collectionTitle } from "../../lib/collections";
import { docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { asSentence, humanizeError } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { needsRole } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";

/** The rules of a collection that holds none. */
const noRules = (namespace: string): DocumentRulesOut => ({
  namespace,
  document_repo: "",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
});

/** A collection's rules in a few words, for the list of the collections inside it. */
export function rulesSummary(rules: DocumentRulesOut | null | undefined): string {
  const parts: string[] = [];
  if (holdsDrafts(rules)) parts.push(docsText("ui.review.summary_drafts"));
  const n = rules?.protected_prefixes.length ?? 0;
  if (n > 0) parts.push(docsCount("ui.review.summary_prefixes", n));
  return parts.length ? parts.join(" · ") : docsText("ui.review.summary_none");
}

/** What Apply sends a child holding `held`: the parent's prefixes it lacks after its own,
 *  and Agent drafts when the parent holds them and it does not; null when it lacks none. */
export function childPatch(rules: DocumentRulesOut, held: DocumentRulesOut | null): DocumentRulesPatch | null {
  const patch: DocumentRulesPatch = {};
  const parentPrefixes = rules.protected_prefixes.map((p) => p.prefix);
  const prefixes = prefixesWith(held, parentPrefixes);
  if (prefixes) patch.protected_prefixes = prefixes;
  if (holdsDrafts(rules) && !holdsDrafts(held)) patch.document_review = rules.document_review;
  return Object.keys(patch).length ? patch : null;
}

/** The words a refused save is told in. */
function refusal(e: unknown): string {
  if (e instanceof ApiError && e.status === 404 && e.code !== "RESOURCE_NOT_FOUND")
    return docsText("ui.review.not_served");
  return e instanceof ApiError && e.serverMessage ? asSentence(e.serverMessage) : humanizeError(e);
}

/** Apply's result on one child, and the note it then shows in the list: it was read and
 *  lacks a rule (`ui.review.lacks`), or Apply passed it without reading it. */
type ChildResult = { namespace: string; said: string; ok: boolean; note: string | null };

/** Apply on one child: skipped unless the person administers it, else what it lacks of
 *  `rules`, read just before, added to what it holds. */
async function applyTo(org: string, rules: DocumentRulesOut, child: CollectionEntry): Promise<ChildResult> {
  const name = collectionTitle(child);
  const namespace = child.namespace;
  if (child.role !== "admin") {
    const said = docsText("ui.review.apply_skipped", { name });
    return { namespace, said, ok: false, note: docsText("ui.review.not_administered") };
  }
  let patch: DocumentRulesPatch | null = null;
  try {
    patch = childPatch(rules, await storedDocumentRules(org, namespace));
    if (patch) await setCollectionDocumentRules(org, namespace, patch);
    return {
      namespace,
      said: docsText(patch ? "ui.review.apply_done" : "ui.review.apply_held", { name }),
      ok: true,
      note: null,
    };
  } catch (e) {
    // a child whose rules were read still lacks what was sent; one not read is not known to
    const said = docsText("ui.review.failed", { name, reason: refusal(e) });
    return { namespace, said, ok: false, note: patch ? docsText("ui.review.lacks") : null };
  }
}

export function DocumentRulesDialog({
  org,
  collection,
  rows,
  onClose,
}: {
  org: string;
  collection: CollectionEntry;
  /** Every collection the caller reads, with their rules. */
  rows: CollectionEntry[];
  onClose: () => void;
}) {
  const mounted = useMounted();
  const whoami = useStore((s) => s.whoami);
  const title = collectionTitle(collection);
  // Read here, not taken from the list's row: that copy may be older, and a list that could
  // not read the rules serves none for a collection that holds some.
  const [rules, setRules] = useState<DocumentRulesOut | null>(null);
  const [unread, setUnread] = useState<string | null>(null);
  // The note each child shows after the last save or Apply, by namespace.
  const [notes, setNotes] = useState<ReadonlyMap<string, string>>(new Map());
  const [saving, setSaving] = useState(false);
  const [applied, setApplied] = useState<ChildResult[] | null>(null);
  const children = useMemo(() => collectionsBelow(collection.namespace, rows), [collection.namespace, rows]);
  const admin = collection.role === "admin";
  const lockedReason = admin ? null : needsRole("admin", title);
  const personReason = rulesLockedReason(whoami);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const held = await storedDocumentRules(org, collection.namespace, { signal });
        if (live()) setRules(held ?? noRules(collection.namespace));
      } catch (e) {
        if (live()) setUnread(humanizeError(e, { read: true }));
      }
    },
    [org, collection.namespace],
  );

  /** One change with the controls locked: the refusal's words, or null once made. */
  const run = async (change: () => Promise<unknown>): Promise<string | null> => {
    setSaving(true);
    try {
      await change();
      return null;
    } catch (e) {
      return refusal(e);
    } finally {
      if (mounted.current) setSaving(false);
    }
  };

  const send = async (patch: DocumentRulesPatch) => {
    const r = await setCollectionDocumentRules(org, collection.namespace, patch);
    // The tree's icons and other places' copies of the list read it again.
    invalidateSharedCollections();
    if (!mounted.current) return r;
    setRules(r.rules);
    // A child is marked as lacking only the rules Apply adds: the server also names one
    // whose automatic anchors or repository differ, which Apply leaves as they are.
    if (patch.protected_prefixes !== undefined || patch.document_review !== undefined)
      setNotes(new Map(r.children_without.map((ns) => [ns, docsText("ui.review.lacks")])));
    toast(docsText("ui.review.saved"), "ok");
    return r;
  };

  // An anchor rule's save: the answer goes back to the control, which says when the server
  // ignored the field; a refusal is said here.
  const saveAnchors = async (patch: AnchorRulesPatch) => {
    setSaving(true);
    try {
      return await send(patch);
    } catch (e) {
      toast(refusal(e), "error");
      return null;
    } finally {
      if (mounted.current) setSaving(false);
    }
  };

  // The edit applies to the prefixes read just before it: the list sent replaces the stored
  // one, and one built on the dialog's copy would drop a prefix another admin set since.
  const editPrefixes = (edit: PrefixEdit) =>
    run(async () => {
      const held = await storedDocumentRules(org, collection.namespace);
      const next = prefixesAfter(held, edit);
      if (next) await send({ protected_prefixes: next });
      else if (mounted.current) setRules(held ?? noRules(collection.namespace));
    });

  // One child at a time, so each call is built on the child's rules read just before it.
  const applyToChildren = async (parent: DocumentRulesOut) => {
    setSaving(true);
    const results: ChildResult[] = [];
    for (const child of children) results.push(await applyTo(org, parent, child));
    invalidateSharedCollections();
    if (!mounted.current) return;
    setApplied(results);
    setNotes(new Map(results.flatMap((r) => (r.note ? [[r.namespace, r.note] as const] : []))));
    setSaving(false);
  };

  const nothingToApply = !holdsDrafts(rules) && !holdsPrefixes(rules);
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !saving && onClose()}
      title={docsText("ui.review.dialog_title", { collection: title })}
      className="w-full max-w-[600px]"
    >
      <div className="space-y-5">
        <p className="m-0 text-sm" data-testid="rules-one-collection">
          {docsText("ui.review.one_collection")} {docsText("ui.review.no_reminder")}
        </p>
        {lockedReason && <p className="m-0 text-xs text-text-muted">{lockedReason}</p>}
        {!rules && !unread && <Loading label={docsText("ui.review.loading")} />}
        {unread && <Alert role="alert" state="danger" text={unread} />}
        {rules && (
          <>
            {/* Every rule of a collection is a person's to change: the anchor rules too. */}
            <NamespaceAnchorSettings
              org={org}
              rules={rules}
              locked={!admin || saving || personReason !== null}
              lockedReason={null}
              save={saveAnchors}
            >
              <AgentDraftsControl
                idPrefix="collection-rules"
                stored={rules.document_review === "off" ? "off" : "agent_drafts"}
                locked={!admin || saving}
                lockedReason={lockedReason}
                save={(value: DocumentReview) => run(() => send({ document_review: value }))}
              />
              <ProtectedPrefixesControl
                idPrefix="collection-rules"
                stored={rules.protected_prefixes}
                locked={!admin || saving}
                lockedReason={lockedReason}
                save={editPrefixes}
              />
            </NamespaceAnchorSettings>
            <section aria-labelledby="collection-rules-children" className="space-y-2">
              <h3 id="collection-rules-children" className="m-0 text-sm font-medium">
                {docsText("ui.review.children")}
              </h3>
              {children.length === 0 ? (
                <p className="m-0 text-xs text-text-muted">{docsText("ui.review.children_none")}</p>
              ) : (
                <ul className="m-0 list-none space-y-1 p-0 text-sm">
                  {children.map((c) => (
                    <li key={c.namespace} className="flex flex-wrap justify-between gap-2">
                      <span>{collectionTitle(c)}</span>
                      <span className="text-xs text-text-muted">
                        {rulesSummary(c.document_rules)}
                        {notes.has(c.namespace) ? ` · ${notes.get(c.namespace)}` : ""}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              {children.length > 0 && (
                <>
                  <p className="m-0 text-xs text-text-muted">{docsText("ui.review.apply_adds")}</p>
                  <Button
                    type="secondary"
                    htmlType="button"
                    onClick={() => void applyToChildren(rules)}
                    disabled={saving || !admin || personReason !== null || nothingToApply}
                    loading={saving}
                  >
                    {docsText("ui.review.apply")}
                  </Button>
                </>
              )}
              {applied && (
                <ul className="m-0 list-none space-y-0.5 p-0 text-xs" role="status" data-testid="rules-applied">
                  {applied.map((r) => (
                    <li key={r.namespace} className={r.ok ? "text-text-muted" : "text-danger"}>
                      {r.said}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={saving}>
          {docsText("ui.dialog.close")}
        </Button>
      </ModalFooter>
    </Modal>
  );
}
