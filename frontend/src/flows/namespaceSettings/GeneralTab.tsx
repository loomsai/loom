import type { Ref } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { DocumentRulesOut, NamespaceInfo, NamespaceRegisterFields, RegisterResult } from "../../api";
import type { PrefixEdit } from "../../api/documentRules";
import { Alert, Unavailable } from "../../components/ui";
import { NamespaceAnchorSettings } from "../../components/docs/NamespaceAnchorSettings";
import { COST_CAP_EFFECT } from "../../lib/costCap";
import { NAMESPACE_FIELD_LABELS } from "../../lib/namespaceFields";
import { ownerLine } from "../../lib/namespaceUpdate";
import { notAppliedLine } from "../../lib/notApplied";
import { oneOf } from "../../lib/oneOf";
import { AgentDraftsControl, ProtectedPrefixesControl } from "../DocumentRulesControls";
import { NamespaceBudgetAlerts, type BudgetAlertsHandle } from "../NamespaceBudgetAlerts";
import { NamespaceCuratorControl } from "../NamespaceCuratorControl";
import { NamespaceExtractionRules } from "../NamespaceExtractionRules";
import { NamespacePolicyControls, type PolicyControlsHandle, type ReviewPolicy } from "../NamespacePolicyControls";
import { SqlAccessLine } from "../SqlAccessLine";
import type { Hold } from "./fields";
import { NotServed } from "./NotServed";
import { SettingRows } from "./SettingRows";
import { fieldServed } from "./tabs";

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

/** A field's text while it is edited: null shows the stored value. */
export interface FieldDraft {
  draft: string | null;
  edit: (text: string) => void;
  /** Saves a valid value that differs from the stored one, then drops the draft. */
  commit: () => Promise<void>;
}

export interface GeneralTabProps {
  org: string;
  namespace: string;
  /** The row as namespace.get answered it: a field it left out is not served. */
  ns: NamespaceInfo;
  /** A code index's namespace: only what applies to read-only source. */
  isRepo: boolean;
  canManage: boolean;
  canDelete: boolean;
  saving: boolean;
  /** Every control is locked: the caller cannot manage the namespace, or a save is out. */
  locked: boolean;
  /** Why the fields are locked for this caller. */
  lockedReason: string | null;
  /** A key per namespace and open session, so a control's own state starts again. */
  openKey: string;
  description: { draft: string; dirty: boolean; edit: (text: string) => void };
  cap: FieldDraft;
  captureConfidence: FieldDraft;
  budgetAlertsRef: Ref<BudgetAlertsHandle>;
  policyRef: Ref<PolicyControlsHandle>;
  /** The fields an older server answered a save without, which the tab's warning names. */
  unapplied: readonly string[];
  /** Saves the patch: the fields the server answered without, whose drafts stay typed. */
  save: (patch: Partial<NamespaceRegisterFields>) => Promise<string[]>;
  register: (patch: Partial<NamespaceRegisterFields>) => Promise<RegisterResult | null>;
  saveReviewPolicy: (value: ReviewPolicy) => Promise<string | null>;
  saveDocumentRules: (
    change: (held: DocumentRulesOut | null) => Partial<NamespaceRegisterFields> | null,
  ) => Promise<string | null>;
  editPrefixes: (edit: PrefixEdit) => Promise<string | null>;
  /** Reads the namespace again, after a save of its archive, and answers it. */
  reread: () => Promise<NamespaceInfo | null>;
  /** Runs a save of its archive under the dialog's lock. */
  hold: Hold;
  onDelete: () => void;
}

/**
 * A namespace's own settings in this order: its description, how captured conflicts
 * settle, its visibility, cost cap and budget alerts, how people join, its consent and
 * review rules, the curator and extraction rules, its documents' rules, its archive, who
 * reads it through the SQL views, and its danger zone. A repository's shows its
 * description, how people join and its danger zone. A field the server did not return is
 * read-only and says why, in the nested controls too.
 */
export function GeneralTab({
  org,
  namespace,
  ns,
  isRepo,
  canManage,
  canDelete,
  saving,
  locked,
  lockedReason,
  openKey,
  description,
  cap,
  captureConfidence,
  budgetAlertsRef,
  policyRef,
  unapplied,
  save,
  register,
  saveReviewPolicy,
  saveDocumentRules,
  editPrefixes,
  reread,
  hold,
  onDelete,
}: GeneralTabProps) {
  const visibility = ns.visibility || "private";
  const joinPolicy = ns.join_policy || "inherit";
  const joinRules = isRepo ? REPO_JOIN_RULES : NAMESPACE_JOIN_RULES;
  const lockedFor = (field: keyof NamespaceInfo) => locked || !fieldServed(ns, field);
  const notServed = (field: keyof NamespaceInfo) => <NotServed info={ns} field={field} />;
  return (
    <div className="space-y-5">
      {/* The fields stay in view, locked, and say once what changing them needs. */}
      {!canManage && (
        <p className="m-0 text-xs text-text-muted" data-testid="settings-locked">
          {lockedReason}
        </p>
      )}
      {!isRepo && (
        <p className="m-0 text-xs text-text-muted" data-testid="settings-owner">
          {ownerLine(ns, namespace)}
        </p>
      )}
      <div className="flex items-end gap-2">
        <div className="min-w-0 flex-1">
          <TextField
            id="ns-settings-description"
            label={NAMESPACE_FIELD_LABELS.description}
            value={description.draft}
            disabled={lockedFor("description")}
            onChange={description.edit}
            onKeyDown={(e) => {
              if (e.key === "Enter" && description.dirty) save({ description: description.draft });
            }}
            placeholder="What is this namespace for?"
          />
        </div>
        {canManage && description.dirty && (
          <Button
            type="primary"
            htmlType="button"
            onClick={() => save({ description: description.draft })}
            disabled={saving}
          >
            Save
          </Button>
        )}
      </div>
      {notServed("description")}

      {!isRepo && (
        <>
          <div>
            <Select
              label={NAMESPACE_FIELD_LABELS.captured_conflict_policy}
              value={ns.captured_conflict_policy ?? "manual_review"}
              disabled={lockedFor("captured_conflict_policy")}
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
                  description: "Captured conflicts settle by the namespace conflict policy; the rest wait for review.",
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
                  label={NAMESPACE_FIELD_LABELS.captured_conflict_confidence}
                  step="0.01"
                  min="0.5"
                  max="1"
                  value={captureConfidence.draft ?? String(ns.captured_conflict_confidence ?? 0.98)}
                  disabled={lockedFor("captured_conflict_confidence")}
                  onChange={captureConfidence.edit}
                  onBlur={() => void captureConfidence.commit()}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") event.currentTarget.blur();
                  }}
                />
                <p className="mt-1 text-xs text-text-muted">Use a value from 0.50 to 1.00.</p>
                {notServed("captured_conflict_confidence")}
              </div>
            )}
            {notServed("captured_conflict_policy")}
          </div>
          {/* A Select, not radios: each pick saves, and arrow keys in a radio group pick. */}
          <div>
            <Select
              label={NAMESPACE_FIELD_LABELS.visibility}
              value={visibility}
              disabled={lockedFor("visibility")}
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
                  description: "Listed for anyone in the org to find; the How people join setting decides who gets in.",
                },
              ]}
            />
            {notServed("visibility")}
          </div>

          <div>
            <div className="flex items-end gap-2">
              <div className="w-32">
                <NumberField
                  id="ns-cost-cap"
                  label={NAMESPACE_FIELD_LABELS.daily_cost_cap_usd}
                  step="0.01"
                  min="0"
                  value={cap.draft ?? String(ns.daily_cost_cap_usd ?? 0)}
                  disabled={lockedFor("daily_cost_cap_usd")}
                  onChange={cap.edit}
                  onBlur={() => void cap.commit()}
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
              The cap is on this namespace's upstream model and embedding spend over the last 24h. {COST_CAP_EFFECT} 0
              inherits the global default.
            </p>
            {notServed("daily_cost_cap_usd")}
          </div>
          <NamespaceBudgetAlerts ref={budgetAlertsRef} key={openKey} namespace={ns} locked={locked} save={save} />
        </>
      )}

      <div>
        <Select
          label={NAMESPACE_FIELD_LABELS.join_policy}
          value={joinPolicy}
          disabled={lockedFor("join_policy")}
          onSelect={(v) => {
            const next = oneOf(
              joinRules.map(([value]) => value),
              v,
            );
            if (next && next !== joinPolicy) save({ join_policy: next });
          }}
          options={joinRules.map(([value, label, description]) => ({ value, label, description }))}
        />
        {notServed("join_policy")}
        <p className="mt-1.5 text-xs text-text-muted">
          {isRepo ? (
            <>
              Right now this repository is{" "}
              <span className="font-medium text-text">
                {ns.effective_join_policy === "approval" ? "restricted" : ns.effective_join_policy || "restricted"}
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
              label={NAMESPACE_FIELD_LABELS.requires_approval}
              aria-describedby="ns-requires-approval-hint"
              checked={!!ns.requires_approval}
              disabled={lockedFor("requires_approval")}
              onCheckedChange={(c) => save({ requires_approval: c === true })}
            />
            <p id="ns-requires-approval-hint" className="mt-0.5 ml-6 text-xs text-text-muted">
              Writer and admin joins always require approval. Turn this on if even read-only access should be reviewed
              first.
            </p>
            {notServed("requires_approval")}
          </div>

          {/* Prompt capture consent — opt IN. Consent is given, not withdrawn: a query is
          something a person typed, so capturing by default would collect everyone's until
          they found this and objected. Lives with the namespace because that is the
          per-person unit here. Written explicitly true/false rather than true/null so the
          namespace's answer always wins and an operator flipping the server default cannot
          silently re-enable someone. */}
          <div>
            <Checkbox
              label={NAMESPACE_FIELD_LABELS.capture_generation_io}
              aria-describedby="ns-capture-hint"
              checked={ns.capture_generation_io === true}
              disabled={lockedFor("capture_generation_io")}
              onCheckedChange={(c) => save({ capture_generation_io: c === true })}
            />
            <p id="ns-capture-hint" className="mt-0.5 ml-6 text-xs text-text-muted">
              Off unless you tick it, so none of your text is kept. Tick this and loom records your{" "}
              <em>search wording</em> plus the memory text and conversation turns it sends to the model while answering
              &mdash; which is what makes a bad recall diagnosable afterwards. When an operator of this deployment turns
              on unanswered questions, questions several people asked that nothing answered are listed in Documents for
              this namespace's admins. Counts, cost, latency, recall and quality scores are kept either way; those carry
              no text. Applies to this namespace only; takes effect within a minute.
            </p>
            {notServed("capture_generation_io")}
          </div>

          {/* Siblings take distinct keys: once a slot above them is empty React matches
              them by key, and two alike leave a stale copy behind. */}
          <NamespacePolicyControls
            ref={policyRef}
            key={`policy:${openKey}`}
            namespace={ns}
            locked={locked}
            lockedReason={canManage ? null : lockedReason}
            save={save}
            saveReviewPolicy={saveReviewPolicy}
          />

          {/* The server takes a mode on a memory namespace only. */}
          {(ns.kind ?? "memory") === "memory" && (
            <div>
              <NamespaceCuratorControl
                key={`curator:${openKey}`}
                org={org}
                namespace={ns}
                locked={lockedFor("curator_mode")}
                save={save}
              />
              {notServed("curator_mode")}
            </div>
          )}

          {/* Read-only, and only for a caller the dialog judges able to manage the
          namespace: anyone else would send a read the server refuses. */}
          {(ns.kind ?? "memory") === "memory" && canManage && (
            <NamespaceExtractionRules key={`extraction:${openKey}`} org={org} namespace={namespace} />
          )}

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
                {ns.document_rules_note && <p className="m-0 text-xs text-text-muted">{ns.document_rules_note}</p>}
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

          <SettingRows
            key={`rows:${openKey}`}
            tab="general"
            subject={{ kind: "namespace", org, namespace }}
            info={ns}
            admin={canDelete}
            locked={locked}
            reread={reread}
            hold={hold}
          />
        </>
      )}

      {/* Read-only, for every kind of namespace: who reads it through the SQL views. */}
      <SqlAccessLine key={openKey} org={org} namespace={namespace} />

      {unapplied.length > 0 && (
        <Alert role="status" state="warning" text={notAppliedLine(unapplied, { labels: NAMESPACE_FIELD_LABELS })} />
      )}

      <div className="mt-2 border-t border-border pt-4">
        <div className="mb-2 text-xs font-medium text-danger">Danger zone</div>
        <div className="flex items-start justify-between gap-3">
          <p className="text-xs text-text-muted">
            Delete deactivates the namespace. Existing data stays queryable for forensics. To erase its data, switch to
            it and use Erase data on Holds and erasures → Erasures before you delete it.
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
  );
}
