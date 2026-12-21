import { useId, useRef, useState } from "react";
import { Tabs } from "@clickhouse/click-ui/Tabs";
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
import { refusalLine } from "../lib/errorWords";
import { Modal } from "../components/ui/Modal";
import { NAMESPACE_FIELD_LABELS } from "../lib/namespaceFields";
import { notApplied, requireApplied } from "../lib/notApplied";
import { Loading, SectionHeading } from "../components/ui";
import { TabTrigger } from "../components/ui/TabTrigger";
import type { BudgetAlertsHandle } from "./NamespaceBudgetAlerts";
import type { PolicyControlsHandle, ReviewPolicy } from "./NamespacePolicyControls";
import { AnswersTab } from "./namespaceSettings/AnswersTab";
import { GeneralTab } from "./namespaceSettings/GeneralTab";
import type { Hold } from "./namespaceSettings/fields";
import { GovernanceTab } from "./namespaceSettings/GovernanceTab";
import { readOnlySections, SETTINGS_TAB_TITLE, tabsShown, type SettingsTab } from "./namespaceSettings/tabs";
import { VectorSearchTab } from "./namespaceSettings/VectorSearchTab";

// What a turn-on of the review rule is told while a rollout is under way.
const ROLLOUT_UNFINISHED = "Not every replica enforces the policy yet. Try again when the rollout is done.";
// The server's words for a turn-on refused until every replica enforces the rule
// (server/identity/app/namespace.py).
const ROLLOUT_REFUSAL = "not every replica enforces the review policy";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** A repository's name ("owner/name @ branch"), which its reasons name it by. */
  label?: string;
}

/**
 * Namespace-level settings, on the General, Answers, Governance and Vector search tabs for
 * a caller who manages the namespace, a repository's included. Below that the dialog is one
 * pane with no tab bar: General with every field locked, then the vector search method
 * read-only. SEPARATE from MembersDialog so admins don't accidentally flip namespace-wide
 * knobs while doing per-person invitations.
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
  // The fields an older server answered a save without, until a later save of each is
  // applied: the dialog's warning names them all.
  const [unapplied, setUnapplied] = useState<readonly string[]>([]);
  // The open tab: local, since the dialog is not a route; each opening starts on General.
  const [tab, setTab] = useState<SettingsTab>("general");
  const headingId = useId();
  const openKey = `${key}:${open}`;

  useAbortableEffect(
    async (signal, live) => {
      // A draft never outlives the open session it was typed in: a close that delivers no
      // blur (overlay click, parent-driven close) must not bring it back on reopen.
      setCapEdit(null);
      setCaptureConfidenceEdit(null);
      setUnapplied([]);
      setTab("general");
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
  // An admin of the namespace: it deletes the namespace, and alone reads and changes its
  // attribution opt-out list, which the owner completing the registration does not.
  const admin = restricted ? misses.length === 0 : isNamespaceAdmin(whoami, rows, namespace);

  // Repository mode: a code index shows only what applies to read-only source —
  // description, the join rule, danger zone.
  const isRepo = ns?.kind === "code";
  // A repository's admins are its maintainers, and it is named by its label.
  const name = isRepo ? (label ?? namespace) : namespace;
  const adminWord = isRepo ? "maintainer" : "admin";
  const needsAdmin = manageLine(
    whoami,
    holdsDirectRow(rows, namespace),
    isRepo,
    name,
    rows?.find((r) => r.namespace === namespace)?.token_role,
  );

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
      // A field the server ignored was not saved: no success is said, and its draft stays.
      const missed = notApplied(answer, Object.keys(patch));
      if (!missed.length) toast("Settings saved", "ok");
      const next = await getNamespace({ org, namespace });
      // The dialog moved to another namespace while this save was in flight.
      if (keyRef.current !== savedKey) return answer;
      setLoaded({ key: savedKey, info: next });
      if (patch.description !== undefined && !missed.includes("description")) {
        setDescDraft(next?.description || "");
        setDescDirty(false);
      }
      if (patch.captured_conflict_confidence !== undefined && !missed.includes("captured_conflict_confidence")) {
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
  // Saves `patch` and returns the fields the server answered without, whose drafts stay
  // under the dialog's warning; none for a save that was applied, failed or answered after
  // the dialog moved on.
  const save = async (patch: Partial<NamespaceRegisterFields>): Promise<string[]> => {
    const savedKey = key;
    const answer = await register(patch);
    if (!answer || keyRef.current !== savedKey) return [];
    const sent = Object.keys(patch);
    const missed = notApplied(answer, sent);
    setUnapplied((held) => [...held.filter((f) => !sent.includes(f)), ...missed]);
    return missed;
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
      else refused = refusalLine(e);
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
        requireApplied("namespace.register", r, Object.keys(patch), { labels: NAMESPACE_FIELD_LABELS });
        toast("Settings saved", "ok");
      }
    } catch (e) {
      refused = refusalLine(e);
    }
    const next = await getNamespace({ org, namespace }).catch(() => ns);
    setSaving(false);
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return refused;
  };

  // The namespace read again after a setting row's save; the dialog shows it unless it
  // moved on.
  const reread = async () => {
    const savedKey = key;
    const next = await getNamespace({ org, namespace });
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return next;
  };

  // A setting row's save holds the lock every save here holds: namespace.register sends
  // back every setting it read, so a save that overlapped another could undo it.
  const hold: Hold = async (run) => {
    setSaving(true);
    try {
      return await run();
    } finally {
      setSaving(false);
    }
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
    // A cap the server answered without stays typed under the dialog's warning.
    if (capDraft.trim() !== "" && Number.isFinite(v) && v >= 0 && v !== (ns.daily_cost_cap_usd ?? 0)) {
      if ((await save({ daily_cost_cap_usd: v })).length) return;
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
      if ((await save({ captured_conflict_confidence: value })).length) return;
    }
    setCaptureConfidenceEdit(null);
  };

  const onDelete = async () => {
    if (
      !(await confirmAction({
        title: `Delete namespace "${namespace}"?`,
        message:
          "The namespace is deactivated. Existing memories and grants stay queryable for forensics. To erase its data, switch to it and use Erase data on Holds and erasures → Erasures before you delete it.",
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

  const locked = !canManage || saving;
  const subject = { kind: "namespace", org, namespace } as const;
  const tabs = tabsShown(subject, canManage);
  const stacked = readOnlySections(subject, canManage);
  const body = (t: SettingsTab, info: NamespaceInfo) => {
    if (t === "answers") return <AnswersTab />;
    if (t === "governance")
      return (
        <GovernanceTab
          key={`governance:${openKey}`}
          subject={subject}
          info={info}
          admin={admin}
          locked={locked}
          reread={reread}
          hold={hold}
          repository={isRepo}
        />
      );
    if (t === "vector_search")
      return <VectorSearchTab key={`vector:${openKey}`} org={org} namespace={namespace} repository={isRepo} />;
    return (
      <GeneralTab
        org={org}
        namespace={namespace}
        ns={info}
        isRepo={isRepo}
        canManage={canManage}
        canDelete={admin}
        saving={saving}
        locked={locked}
        lockedReason={lockedReason}
        openKey={openKey}
        description={{
          draft: descDraft,
          dirty: descDirty,
          edit: (value) => {
            setDescDraft(value);
            setDescDirty(value !== (info.description || ""));
          },
        }}
        cap={{ draft: capDraft, edit: (text) => setCapEdit({ key, text }), commit: commitCap }}
        captureConfidence={{
          draft: captureConfidenceDraft,
          edit: (text) => setCaptureConfidenceEdit({ key, text }),
          commit: commitCaptureConfidence,
        }}
        budgetAlertsRef={budgetAlertsRef}
        policyRef={policyRef}
        unapplied={unapplied}
        save={save}
        register={register}
        saveReviewPolicy={saveReviewPolicy}
        saveDocumentRules={saveDocumentRules}
        editPrefixes={editPrefixes}
        reread={reread}
        hold={hold}
        onDelete={() => void onDelete()}
      />
    );
  };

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
      {!ns && <Loading label="Loading namespace settings" />}
      {ns &&
        (tabs.length > 0 ? (
          <Tabs value={tab} onValueChange={(v) => setTab(oneOf(tabs, v) ?? "general")}>
            <Tabs.TriggersList className="mb-4" aria-label="Settings">
              {tabs.map((t) => (
                <TabTrigger key={t} value={t}>
                  {SETTINGS_TAB_TITLE[t]}
                </TabTrigger>
              ))}
            </Tabs.TriggersList>
            {/* Every tab stays mounted, the inactive ones hidden: a tab switch reads nothing
                again and keeps what a tab read and its unsaved drafts. */}
            {tabs.map((t) => (
              <Tabs.Content key={t} value={t} forceMount className="data-[state=inactive]:hidden">
                {body(t, ns)}
              </Tabs.Content>
            ))}
          </Tabs>
        ) : (
          // Below admin: one pane, its sections stacked, each read-only.
          <div className="space-y-6">
            {stacked.map((t) => (
              <section key={t} aria-labelledby={`${headingId}-${t}`}>
                <SectionHeading label={SETTINGS_TAB_TITLE[t]} level={3} id={`${headingId}-${t}`} />
                {body(t, ns)}
              </section>
            ))}
          </div>
        ))}
    </Modal>
  );
}
