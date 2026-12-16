import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  getNamespace,
  reregisterNamespace,
  deleteNamespace,
  type DocumentRulesOut,
  type NamespaceInfo,
  type NamespaceRegisterFields,
  type RegisterResult,
} from "../api";
import { type PrefixEdit, prefixesAfter } from "../api/documentRules";
import { useStore } from "../lib/state";
import { isNamespaceAdmin } from "../lib/role";
import { canUpdateNamespace, restrictedMisses, restrictedReason } from "../lib/namespaceUpdate";
import { useGrantRows } from "../lib/useGrantRows";
import { holdsDirectRow, manageLine, unreadLine } from "../lib/callReason";
import { toast, toastError } from "../components/Toast";
import { confirmAction } from "../components/ConfirmDialog";
import { useAbortableEffect } from "../lib/hooks";
import { oneOf } from "../lib/oneOf";
import { ApiError } from "../lib/errors";
import { asSentence, humanizeError } from "../lib/errorWords";
import { Modal } from "../components/ui/Modal";
import { Loading, Unavailable } from "../components/ui";
import { COST_CAP_EFFECT } from "../lib/costCap";
import { NamespaceBudgetAlerts, type BudgetAlertsHandle } from "./NamespaceBudgetAlerts";
import { NamespaceCuratorControl } from "./NamespaceCuratorControl";
import { NamespaceExtractionRules } from "./NamespaceExtractionRules";
import { NamespacePolicyControls, type PolicyControlsHandle, type ReviewPolicy } from "./NamespacePolicyControls";
import { AgentDraftsControl, ProtectedPrefixesControl } from "./DocumentRulesControls";
import { NamespaceVectorSearchControl } from "./NamespaceVectorSearchControl";
import { SqlAccessLine } from "./SqlAccessLine";
import { NamespaceAnchorSettings } from "../components/docs/NamespaceAnchorSettings";
import { docsText } from "../lib/docsText";
import { notApplied } from "../lib/notApplied";

// What a turn-on of the review rule is told while a rollout is under way.
const ROLLOUT_UNFINISHED = "Not every replica enforces the policy yet. Try again when the rollout is done.";
// The server's words for a turn-on refused until every replica enforces the rule
// (server/identity/app/namespace.py).
const ROLLOUT_REFUSAL = "not every replica enforces the review policy";

const REPO_JOIN_RULES = [
  ["open", "Open", "Anyone in the org joins instantly as a reader."],
  ["approval", "Restricted", "A maintainer approves each reader."],
  ["closed", "Closed", "Nobody can request; maintainers add readers by name."],
] as const;

const NAMESPACE_JOIN_RULES = [
  ["inherit", "Inherit", "Follow visibility: public rows join instantly as viewer, private rows ask an admin."],
  ["open", "Open", "Anyone in the org joins instantly as viewer; writer and admin still ask."],
  ["approval", "Approval", "Every join waits for an admin's approval."],
  ["closed", "Closed", "Nobody self-joins; admins add members directly."],
] as const;

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** A repository's name ("owner/name @ branch"), which its reasons name it by. */
  label?: string;
}

/**
 * Namespace-level settings: description, visibility, approval gate,
 * delete. SEPARATE from MembersDialog so admins don't accidentally
 * flip namespace-wide knobs while doing per-person invitations.
 *
 * Members dialog = "people in this namespace + their roles"
 * Settings dialog = "what is this namespace"
 *
 * Both open from Namespaces in your org's "Namespaces you manage" section.
 */
export function NamespaceSettingsDialog({ open, onOpenChange, org, namespace, label }: Props) {
  const whoami = useStore((s) => s.whoami);
  // A loaded row is kept with the (org, namespace) it was read for, so a row read for a
  // previous namespace is never shown under this one or used to build its save.
  const key = JSON.stringify([org, namespace]);
  const budgetAlertsRef = useRef<BudgetAlertsHandle>(null);
  const policyRef = useRef<PolicyControlsHandle>(null);
  const keyRef = useRef(key);
  keyRef.current = key;
  const [loaded, setLoaded] = useState<{ key: string; info: NamespaceInfo | null } | null>(null);
  const ns = loaded?.key === key ? loaded.info : null;
  const [descDraft, setDescDraft] = useState("");
  const [descDirty, setDescDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  // The cost-cap field's text while it is being edited, kept with the namespace it was typed
  // for; null (or another namespace's draft) shows the stored cap.
  const [capEdit, setCapEdit] = useState<{ key: string; text: string } | null>(null);
  const capDraft = capEdit?.key === key ? capEdit.text : null;
  const [captureConfidenceEdit, setCaptureConfidenceEdit] = useState<{ key: string; text: string } | null>(null);
  const captureConfidenceDraft = captureConfidenceEdit?.key === key ? captureConfidenceEdit.text : null;

  useAbortableEffect(
    async (signal, live) => {
      // A draft never outlives the open session it was typed in: a close that delivers no
      // blur (overlay click, parent-driven close) must not bring it back on reopen.
      setCapEdit(null);
      setCaptureConfidenceEdit(null);
      if (!open) return;
      const info = await getNamespace({ org, namespace }, { signal }).catch(() => null);
      if (!live()) return;
      setLoaded({ key, info });
      setDescDraft(info?.description || "");
      setDescDirty(false);
    },
    [open, org, namespace],
  );

  // The caller's grants: App's boot read, else this dialog's own (a restricted row's gate
  // wants the grant even under an admin claim). Null until read, and on a failed read.
  const grants = useGrantRows(org, open);
  const rows = grants.rows;
  // The restricted gate (`restrictedMisses`) decides both settings and Delete on a restricted
  // row; elsewhere namespace.register's update path also admits the owner of an
  // auto-registered row, and namespace.delete needs ADMIN on the namespace.
  const restricted = ns?.classification === "restricted";
  const misses = restricted ? restrictedMisses(whoami, rows, { org, namespace }) : [];
  const canManage = restricted ? misses.length === 0 : canUpdateNamespace(whoami, rows, { org, namespace }, ns);
  const canDelete = restricted ? misses.length === 0 : isNamespaceAdmin(whoami, rows, namespace);

  // Repository mode: a code index shows only what applies to read-only source —
  // description, the join rule, danger zone.
  const isRepo = ns?.kind === "code";
  // A repository's admins are its maintainers, and it is named by its label.
  const name = isRepo ? (label ?? namespace) : namespace;
  const adminWord = isRepo ? "maintainer" : "admin";
  const needsAdmin = manageLine(whoami, holdsDirectRow(rows, namespace), isRepo, name);

  // Why the fields are locked. While the grants or whoami are unread (or the read failed),
  // say so, never a role the caller may well hold. On a restricted row, from what its gate
  // finds missing: the token's parts, the direct grant, or both; with neither, the token is
  // scoped per namespace and the server decides.
  const unread = rows === null || !whoami;
  const lockedReason = restricted
    ? restrictedReason(grants, whoami, { org, namespace }, { name, adminWord, what: "its settings" })
    : unread
      ? unreadLine(grants.loading || !whoami, name)
      : needsAdmin;

  // The answer, or null for a save that failed and was said. A control that saves a field
  // a server a release behind may not know calls this and says itself that a field named in
  // `ignored_args` was not saved; every other control saves through `save`.
  const register = async (patch: Partial<NamespaceRegisterFields>): Promise<RegisterResult | null> => {
    if (!ns) return null;
    const savedKey = key;
    setSaving(true);
    try {
      const answer = await reregisterNamespace({ org, namespace }, ns, patch);
      // A field the server ignored was not saved: the caller says so.
      if (!notApplied(answer, Object.keys(patch)).length) toast("Settings saved", "ok");
      const next = await getNamespace({ org, namespace });
      // The dialog moved to another namespace while this save was in flight.
      if (keyRef.current !== savedKey) return answer;
      setLoaded({ key: savedKey, info: next });
      if (patch.description !== undefined) {
        setDescDraft(next?.description || "");
        setDescDirty(false);
      }
      if (patch.captured_conflict_confidence !== undefined) {
        setCaptureConfidenceEdit(null);
      }
      return answer;
    } catch (e) {
      toastError("Save failed", e);
      return null;
    } finally {
      setSaving(false);
    }
  };
  const save = async (patch: Partial<NamespaceRegisterFields>) => {
    const answer = await register(patch);
    const field = answer ? notApplied(answer, Object.keys(patch))[0] : undefined;
    if (field) toast(docsText("ui.not_saved_write", { field }), "info");
  };

  // The review rule's own save: a refusal is answered in words for the control to show
  // beside its Select, and the row is read again either way, so the Select shows what
  // is stored.
  const saveReviewPolicy = async (value: ReviewPolicy): Promise<string | null> => {
    if (!ns) return null;
    const savedKey = key;
    setSaving(true);
    let refused: string | null = null;
    try {
      await reregisterNamespace({ org, namespace }, ns, { review_policy: value });
      toast("Settings saved", "ok");
    } catch (e) {
      // A 503 has other causes too (a store that did not answer, a busy pool): only the
      // rollout refusal is worded here.
      if (e instanceof ApiError && e.status === 503 && e.serverMessage.startsWith(ROLLOUT_REFUSAL))
        refused = ROLLOUT_UNFINISHED;
      else refused = e instanceof ApiError && e.serverMessage ? asSentence(e.serverMessage) : humanizeError(e);
    }
    // A read that fails leaves the row as it was, with the rule the server took.
    const next = await getNamespace({ org, namespace }).catch(() =>
      refused === null ? { ...ns, review_policy: value } : ns,
    );
    setSaving(false);
    // The dialog moved to another namespace while this save was in flight.
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return refused;
  };

  // A document rule's own save, as the review rule's: the refusal's words for the control,
  // and the row read again either way. `change` builds the fields from the row read just
  // before, which the call re-registers: a prefix list replaces the stored one, and one built
  // on the dialog's copy would drop a prefix another admin set since. Null sends nothing.
  const saveDocumentRules = async (
    change: (held: DocumentRulesOut | null) => Partial<NamespaceRegisterFields> | null,
  ): Promise<string | null> => {
    if (!ns) return null;
    const savedKey = key;
    setSaving(true);
    let refused: string | null = null;
    try {
      const stored = await getNamespace({ org, namespace });
      const patch = stored && change(stored.document_rules ?? null);
      if (stored && patch) {
        const r = await reregisterNamespace({ org, namespace }, stored, patch);
        // A server a release behind names the document rule fields among those it ignored.
        if (notApplied(r, Object.keys(patch)).length) refused = docsText("ui.review.rules_unknown");
        else toast("Settings saved", "ok");
      }
    } catch (e) {
      refused = e instanceof ApiError && e.serverMessage ? asSentence(e.serverMessage) : humanizeError(e);
    }
    const next = await getNamespace({ org, namespace }).catch(() => ns);
    setSaving(false);
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return refused;
  };

  const editPrefixes = (edit: PrefixEdit) =>
    saveDocumentRules((held) => {
      const next = prefixesAfter(held, edit);
      return next ? { protected_prefixes: next } : null;
    });

  // Blur (and Enter, which blurs) commits a finite non-negative cap that differs from the
  // stored one; anything else — empty, partial, negative — reverts without a request.
  const commitCap = async () => {
    if (capDraft === null || !ns) return;
    const v = Number(capDraft);
    if (capDraft.trim() !== "" && Number.isFinite(v) && v >= 0 && v !== (ns.daily_cost_cap_usd ?? 0)) {
      await save({ daily_cost_cap_usd: v });
    }
    setCapEdit(null);
  };

  const commitCaptureConfidence = async () => {
    if (captureConfidenceDraft === null || !ns) return;
    const value = Number(captureConfidenceDraft);
    if (
      captureConfidenceDraft.trim() !== "" &&
      Number.isFinite(value) &&
      value >= 0.5 &&
      value <= 1 &&
      value !== (ns.captured_conflict_confidence ?? 0.98)
    ) {
      await save({ captured_conflict_confidence: value });
    }
    setCaptureConfidenceEdit(null);
  };

  const onDelete = async () => {
    if (
      !(await confirmAction({
        title: `Delete namespace "${namespace}"?`,
        message:
          "The namespace is deactivated. Existing memories and grants stay queryable for forensics. To erase its data, switch to it and use Erase data on Audit log → Erasures before you delete it.",
        confirmLabel: "Delete namespace",
        danger: true,
      }))
    )
      return;
    setSaving(true);
    try {
      const r = await deleteNamespace({ org, namespace });
      if (r.deleted) {
        toast(`Deleted ${namespace}`, "ok");
        onOpenChange(false);
        setTimeout(() => location.reload(), 600);
      } else {
        toast(`Namespace already inactive or not found`, "info");
      }
    } catch (e) {
      toastError("Delete failed", e);
    } finally {
      setSaving(false);
    }
  };

  const visibility = ns?.visibility || "private";
  const joinPolicy = ns?.join_policy || "inherit";
  const joinRules = isRepo ? REPO_JOIN_RULES : NAMESPACE_JOIN_RULES;
  const locked = !canManage || saving;

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={`Settings · ${namespace}`}
      className="w-full max-w-[600px]"
      onEscapeKeyDown={(e) => {
        // Escape while editing a number restores it; the next Escape closes the dialog.
        const cancelledBudgetDraft = budgetAlertsRef.current?.cancelDrafts() ?? false;
        const cancelledPolicyDraft = policyRef.current?.cancelDrafts() ?? false;
        if (capDraft === null && !cancelledBudgetDraft && !cancelledPolicyDraft) return;
        e.preventDefault();
        setCapEdit(null);
      }}
    >
      <div>
        {!ns && <Loading label="Loading namespace settings" />}
        {ns && (
          <div className="space-y-5">
            {/* The fields stay in view, locked, and say once what changing them needs. */}
            {!canManage && (
              <p className="m-0 text-xs text-text-muted" data-testid="settings-locked">
                {lockedReason}
              </p>
            )}
            <div className="flex items-end gap-2">
              <div className="min-w-0 flex-1">
                <TextField
                  id="ns-settings-description"
                  label="Description"
                  value={descDraft}
                  disabled={locked}
                  onChange={(value) => {
                    setDescDraft(value);
                    setDescDirty(value !== (ns.description || ""));
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && descDirty) save({ description: descDraft });
                  }}
                  placeholder="What is this namespace for?"
                />
              </div>
              {canManage && descDirty && (
                <Button
                  type="primary"
                  htmlType="button"
                  onClick={() => save({ description: descDraft })}
                  disabled={saving}
                >
                  Save
                </Button>
              )}
            </div>

            {!isRepo && (
              <>
                <div>
                  <Select
                    label="Captured-memory conflicts"
                    value={ns.captured_conflict_policy ?? "manual_review"}
                    disabled={locked}
                    onSelect={(value) => {
                      const next = value === "resolver_update" ? "resolver_update" : "manual_review";
                      if (next !== (ns.captured_conflict_policy ?? "manual_review")) {
                        save({ captured_conflict_policy: next });
                      }
                    }}
                    options={[
                      {
                        value: "manual_review",
                        label: "Like other memories",
                        description:
                          "Captured conflicts settle by the namespace conflict policy; the rest wait for review.",
                      },
                      {
                        value: "resolver_update",
                        label: "Also accept confident captured updates",
                        description:
                          "Also retire the older of two captured memories when the resolver judges an update at the confidence below.",
                      },
                    ]}
                  />
                  {ns.captured_conflict_policy === "resolver_update" && (
                    <div className="mt-2 max-w-48">
                      <NumberField
                        id="ns-captured-conflict-confidence"
                        label="Minimum confidence"
                        step="0.01"
                        min="0.5"
                        max="1"
                        value={captureConfidenceDraft ?? String(ns.captured_conflict_confidence ?? 0.98)}
                        disabled={locked}
                        onChange={(value) => setCaptureConfidenceEdit({ key, text: value })}
                        onBlur={() => void commitCaptureConfidence()}
                        onKeyDown={(event) => {
                          if (event.key === "Enter") event.currentTarget.blur();
                        }}
                      />
                      <p className="mt-1 text-xs text-text-muted">Use a value from 0.50 to 1.00.</p>
                    </div>
                  )}
                </div>
                {/* A Select, not radios: each pick saves, and arrow keys in a radio group pick. */}
                <Select
                  label="Visibility"
                  value={visibility}
                  disabled={locked}
                  onSelect={(v) => {
                    const next = oneOf(["private", "public"] as const, v);
                    if (next && next !== visibility) save({ visibility: next });
                  }}
                  options={[
                    {
                      value: "private",
                      label: "Private",
                      description: "Only members you grant. Not listed for the org to join.",
                    },
                    {
                      value: "public",
                      label: "Public",
                      description:
                        "Listed for anyone in the org to find; the How people join setting decides who gets in.",
                    },
                  ]}
                />

                <div>
                  <div className="flex items-end gap-2">
                    <div className="w-32">
                      <NumberField
                        id="ns-cost-cap"
                        label="Daily cost cap (USD)"
                        step="0.01"
                        min="0"
                        value={capDraft ?? String(ns.daily_cost_cap_usd ?? 0)}
                        disabled={locked}
                        onChange={(value) => setCapEdit({ key, text: value })}
                        onBlur={() => void commitCap()}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") e.currentTarget.blur();
                        }}
                      />
                    </div>
                    <span className="pb-2 text-xs text-text-muted">
                      {(ns.daily_cost_cap_usd ?? 0) === 0 ? "inherits the global default" : "per 24h rolling window"}
                    </span>
                  </div>
                  <p className="mt-1.5 text-xs leading-relaxed text-text-muted">
                    The cap is on this namespace's upstream model and embedding spend over the last 24h.{" "}
                    {COST_CAP_EFFECT} 0 inherits the global default.
                  </p>
                </div>
                <NamespaceBudgetAlerts
                  ref={budgetAlertsRef}
                  key={`${key}:${open}`}
                  namespace={ns}
                  locked={locked}
                  save={save}
                />
              </>
            )}

            <div>
              <Select
                label="How people join"
                value={joinPolicy}
                disabled={locked}
                onSelect={(v) => {
                  const next = oneOf(
                    joinRules.map(([value]) => value),
                    v,
                  );
                  if (next && next !== joinPolicy) save({ join_policy: next });
                }}
                options={joinRules.map(([value, label, description]) => ({ value, label, description }))}
              />
              <p className="mt-1.5 text-xs text-text-muted">
                {isRepo ? (
                  <>
                    Right now this repository is{" "}
                    <span className="font-medium text-text">
                      {ns.effective_join_policy === "approval"
                        ? "restricted"
                        : ns.effective_join_policy || "restricted"}
                    </span>
                    . Every repository is listed and searchable once you read it; only the way in differs. Readers never
                    write; maintainers are named by an org admin.
                  </>
                ) : (
                  <>
                    Right now this namespace is{" "}
                    <span className="font-medium text-text">{ns.effective_join_policy || "approval"}</span>.
                  </>
                )}
              </p>
            </div>

            {!isRepo && (
              <>
                <div>
                  <Checkbox
                    label="Require approval for viewer (read-only) joins too"
                    aria-describedby="ns-requires-approval-hint"
                    checked={!!ns.requires_approval}
                    disabled={locked}
                    onCheckedChange={(c) => save({ requires_approval: c === true })}
                  />
                  <p id="ns-requires-approval-hint" className="mt-0.5 ml-6 text-xs text-text-muted">
                    Writer and admin joins always require approval. Turn this on if even read-only access should be
                    reviewed first.
                  </p>
                </div>

                {/* Prompt capture consent — opt IN. Consent is given, not withdrawn: a query is
                something a person typed, so capturing by default would collect everyone's until
                they found this and objected. Lives with the namespace because that is the
                per-person unit here. Written explicitly true/false rather than true/null so the
                namespace's answer always wins and an operator flipping the server default cannot
                silently re-enable someone. */}
                <div>
                  <Checkbox
                    label="Record what I search and what I store, for debugging"
                    aria-describedby="ns-capture-hint"
                    checked={ns.capture_generation_io === true}
                    disabled={locked}
                    onCheckedChange={(c) => save({ capture_generation_io: c === true })}
                  />
                  <p id="ns-capture-hint" className="mt-0.5 ml-6 text-xs text-text-muted">
                    Off unless you tick it, so none of your text is kept. Tick this and loom records your{" "}
                    <em>search wording</em> plus the memory text and conversation turns it sends to the model while
                    answering &mdash; which is what makes a bad recall diagnosable afterwards. When an operator of this
                    deployment turns on unanswered questions, questions several people asked that nothing answered are
                    listed in the Library for this namespace's admins. Counts, cost, latency, recall and quality scores
                    are kept either way; those carry no text. Applies to this namespace only; takes effect within a
                    minute.
                  </p>
                </div>

                {/* Siblings take distinct keys: once a slot above them is empty React matches
                    them by key, and two alike leave a stale copy behind. */}
                <NamespacePolicyControls
                  ref={policyRef}
                  key={`policy:${key}:${open}`}
                  namespace={ns}
                  locked={locked}
                  lockedReason={canManage ? null : lockedReason}
                  save={save}
                  saveReviewPolicy={saveReviewPolicy}
                />

                {/* The server takes a mode on a memory namespace only. */}
                {(ns.kind ?? "memory") === "memory" && (
                  <NamespaceCuratorControl
                    key={`curator:${key}:${open}`}
                    org={org}
                    namespace={ns}
                    locked={locked}
                    save={save}
                  />
                )}

                {/* Read-only, and only for a caller the dialog judges able to manage the
                namespace: anyone else would send a read the server refuses. */}
                {(ns.kind ?? "memory") === "memory" && canManage && (
                  <NamespaceExtractionRules key={`extraction:${key}:${open}`} org={org} namespace={namespace} />
                )}

                {/* Builds and removes the index with its own calls, never through `save`. */}
                <NamespaceVectorSearchControl key={`vector:${key}:${open}`} org={org} namespace={namespace} />

                {/* The Documents section, read from namespace.get: Agent drafts and the
                protected prefixes, then the anchor rules. A server a release behind serves
                no document rules and the section stays out. */}
                <NamespaceAnchorSettings
                  org={org}
                  rules={ns.document_rules}
                  locked={locked}
                  lockedReason={canManage ? null : lockedReason}
                  save={register}
                >
                  {ns.document_rules && (
                    <div className="space-y-3" data-testid="ns-documents">
                      {ns.document_rules_note && (
                        <p className="m-0 text-xs text-text-muted">{ns.document_rules_note}</p>
                      )}
                      <AgentDraftsControl
                        idPrefix="ns-documents"
                        stored={ns.document_rules.document_review === "off" ? "off" : "agent_drafts"}
                        locked={locked}
                        lockedReason={canManage ? null : lockedReason}
                        save={(value) => saveDocumentRules(() => ({ document_review: value }))}
                      />
                      <ProtectedPrefixesControl
                        idPrefix="ns-documents"
                        stored={ns.document_rules.protected_prefixes}
                        locked={locked}
                        lockedReason={canManage ? null : lockedReason}
                        save={editPrefixes}
                      />
                    </div>
                  )}
                </NamespaceAnchorSettings>
              </>
            )}

            {/* Read-only, for every kind of namespace: who reads it through the SQL views. */}
            <SqlAccessLine key={`${key}:${open}`} org={org} namespace={namespace} />

            <div className="mt-2 border-t border-border pt-4">
              <div className="mb-2 text-xs font-medium text-danger">Danger zone</div>
              <div className="flex items-start justify-between gap-3">
                <p className="text-xs text-text-muted">
                  Delete deactivates the namespace. Existing data stays queryable for forensics. To erase its data,
                  switch to it and use Erase data on Audit log → Erasures before you delete it.
                </p>
                <Unavailable reason={canDelete ? null : lockedReason}>
                  <Button
                    type="danger"
                    htmlType="button"
                    iconLeft="trash"
                    onClick={onDelete}
                    disabled={saving}
                    className="shrink-0"
                  >
                    Delete namespace
                  </Button>
                </Unavailable>
              </div>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
