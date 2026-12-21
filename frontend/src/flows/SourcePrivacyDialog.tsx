/**
 * Privacy and retention… of one source whose copies live in its namespace, for a namespace
 * admin: its retention, previewed and confirmed with the source's name when it deletes
 * stored documents, a Zoom source's deletion of what Zoom deleted (`StoreSection`), its
 * exclusion rules (`SourceRulesSection`), a Slack source's opt-out reaction and a Zoom
 * source's recording links, each confirmed with the name when it removes or exposes
 * content, and its secret policy (`SecretsSection`). A change that rewrote a Slack
 * source's notice shows the new text to post. It reads the source as it opens, so it never
 * edits a list row's older values. Loaded on first use, behind `lazy()`.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Title } from "@clickhouse/click-ui/Title";
import {
  inspectKnowledgeSource,
  setSourceRetention,
  setSourceRules,
  updateKnowledgeSource,
  type KnowledgeSourceUpdateChanges,
  type KnowledgeSourceUpdateResult,
  type SecretPolicy,
  type SetRetentionBody,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert, Loading, SectionHeading } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ApiError } from "../lib/errors";
import { errorLine, humanizeError } from "../lib/errorWords";
import { isRecord } from "../lib/guards";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  allDocumentsOnly,
  allowPatterns,
  effectiveRetentionLine,
  isRuleChange,
  keptWithoutRetention,
  KEEP_PENDING,
  kindLabel,
  linksConfirmLine,
  linksToast,
  okChannelNames,
  optoutConfirmBody,
  optoutConfirmTitle,
  optoutName,
  OPTOUT_WORDS,
  previewDeletes,
  previewSentences,
  PRIVACY_WORDS,
  quietSentence,
  RECORDING_LINKS_HELP,
  RECORDING_LINKS_LABEL,
  retentionDaysProblem,
  retentionNotReady,
  retentionOffToast,
  retentionSavedToast,
  SECRET_POLICY_OPTIONS,
  SOURCE_FIELD_LABELS,
  STOP_DELETION,
  STORE_WORDS,
  waitingLine,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
  type PendingChange,
  type RetentionScope,
  type WouldDelete,
} from "../lib/knowledgeSources";
import { NotAppliedError, requireApplied } from "../lib/notApplied";
import { RetentionFields } from "./RetentionFields";
import { NoticeChanged } from "./SlackNotice";
import { SourceRulesSection } from "./SourceRulesSection";
import { StoreSection } from "./StoreSection";
import { CancelButton, ErrorNote } from "./TaskDialogFrame";

/** A refused retention call in words, by its code and `detail.reason`; the server's own
 *  words for a refusal of the settings, and the usual sentence for anything else. */
export function retentionErrorLine(e: unknown): string {
  if (e instanceof ApiError) {
    const reason = e.detail.reason;
    if (e.code === "AUTH_INSUFFICIENT") return PRIVACY_WORDS.retentionAdminOnly;
    if (e.code === "PRECONDITION_FAILED" && reason === "preview_stale") return PRIVACY_WORDS.stale;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_applied") return PRIVACY_WORDS.applied;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_unreadable") return PRIVACY_WORDS.changeUnreadable;
    if (e.code === "CONFIRM_REQUIRED") return PRIVACY_WORDS.typeName;
    if (e.code === "HOLDS_UNREADABLE") return PRIVACY_WORDS.holds;
    if (e.code === "PRECONDITION_FAILED" && reason === "store_check_required") return STORE_WORDS.required;
    if (e.code === "BAD_CONFIG" && e.serverMessage) return e.serverMessage;
  }
  return humanizeError(e);
}

/** The ids a `change_unreadable` refusal names; null for any other error. */
function unreadableIds(e: unknown): string[] | null {
  if (!(e instanceof ApiError) || e.code !== "PRECONDITION_FAILED" || e.detail.reason !== "change_unreadable")
    return null;
  const ids = e.detail.change_ids;
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : [];
}

/** The change a `change_pending` refusal names; null for any other error. */
function pendingOf(e: unknown): PendingChange | null {
  if (!(e instanceof ApiError) || e.code !== "PRECONDITION_FAILED" || e.detail.reason !== "change_pending") return null;
  return isRecord(e.detail.pending_change) ? (e.detail.pending_change as unknown as PendingChange) : null;
}

/** "" while neither is picked: retention Loom couldn't read is never shown as on or off. */
type OnOff = "" | "on" | "off";

interface Draft {
  on: OnOff;
  days: string;
  scope: RetentionScope;
}

/** The fields as the source holds them; with retention Loom couldn't read, nothing picked. */
function draftOf(d: KnowledgeSourceDetail): Draft {
  if (d.retention_unreadable) return { on: "", days: "", scope: "" };
  const days = d.retention_days ?? 0;
  const scope = d.retention_scope === "discussions" || d.retention_scope === "all" ? d.retention_scope : "";
  return { on: days > 0 ? "on" : "off", days: days > 0 ? String(days) : "30", scope };
}

/** What a save sends: the fields that changed, every picked one when the saved retention
 *  could not be read; null when nothing is to send yet. Notion and Linear always name
 *  `all`, which the server needs there. */
export function retentionChange(d: KnowledgeSourceDetail, draft: Draft): SetRetentionBody | null {
  const unreadable = d.retention_unreadable === true;
  const saved = d.retention_days ?? 0;
  if (draft.on === "off") return unreadable || saved > 0 ? { retention_days: 0 } : null;
  if (draft.on !== "on" || retentionDaysProblem(draft.days)) return null;
  const days = Number(draft.days.trim());
  const body: SetRetentionBody = {};
  if (unreadable || days !== saved) body.retention_days = days;
  if (d.kind === "gdrive") {
    if (!draft.scope) return null;
    if (unreadable || draft.scope !== d.retention_scope) body.retention_scope = draft.scope;
  }
  if (!Object.keys(body).length) return null;
  return allDocumentsOnly(d.kind) ? { ...body, retention_scope: "all" } : body;
}

type Step =
  | { kind: "edit" }
  | { kind: "previewing" }
  | { kind: "quiet"; body: SetRetentionBody; would: WouldDelete | null }
  | { kind: "confirming"; body: SetRetentionBody; would: WouldDelete; stale: boolean }
  | { kind: "turning_off" }
  | { kind: "waiting"; change: PendingChange };

export function SourcePrivacyDialog({
  org,
  namespace,
  source,
  layer,
  openAt,
  onChanged,
  onClose,
}: {
  org: string;
  namespace: string;
  source: Pick<KnowledgeSource, "name" | "kind">;
  /** `confirm` when it opens over Source details. */
  layer?: "dialog" | "confirm";
  /** Opens at the Exclusion rules section: `rule` names the rule whose Remove… takes the
   *  focus, "" (or a rule no longer listed) the section's heading; `setting` the field of a
   *  Slack source's opt-out reaction. */
  openAt?: { rule: string } | { setting: "optout_reaction" };
  /** The server took a change: the list is read again. */
  onChanged: () => void;
  onClose: () => void;
}) {
  const { name } = source;
  const id = { org, namespace };
  const mounted = useMounted();
  const [nonce, setNonce] = useState(0);
  const [detail, setDetail] = useState<KnowledgeSourceDetail | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [draft, setDraft] = useState<Draft>({ on: "", days: "", scope: "" });
  const [step, setStep] = useState<Step>({ kind: "edit" });
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The server's `kind_not_ready` words, under the switch.
  const [refusedKind, setRefusedKind] = useState("");
  // The unreadable changes a refusal named; null before one did.
  const [changeIds, setChangeIds] = useState<string[] | null>(null);
  // Where the Exclusion rules section takes the focus when it is drawn: the rule asked for,
  // then its heading once a rule change read the source again.
  const [rulesAt, setRulesAt] = useState(openAt && "rule" in openAt ? openAt : undefined);
  // A Slack source's notice a retention change rewrote, to post again.
  const [changedNotice, setChangedNotice] = useState("");
  useAbortableEffect(
    async (signal, live) => {
      setDetail(null);
      setLoadError(null);
      try {
        const d = await inspectKnowledgeSource(id, name, { signal });
        if (!live()) return;
        setDetail(d);
        setDraft(draftOf(d));
        setStep({ kind: "edit" });
      } catch (e) {
        if (live()) setLoadError(e);
      }
    },
    [org, namespace, name, nonce],
  );
  /** Reads the source again, back at its fields, with `line` under them. */
  const reload = (line: string | null = null) => {
    setChangeIds(null);
    setError(line);
    setNonce((n) => n + 1);
  };

  // A new step takes the focus to its heading, so a keyboard or screen-reader user lands on
  // what replaced the button they pressed.
  const stepId = useId();
  const moved = useRef(false);
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    document.getElementById(stepId)?.focus();
  }, [step, stepId]);
  const go = (next: Step) => {
    moved.current = true;
    setStep(next);
  };

  const failed = (e: unknown, stay: Step) => {
    const change = pendingOf(e);
    if (change) return go({ kind: "waiting", change });
    const ids = unreadableIds(e);
    if (ids !== null) {
      setChangeIds(ids);
      return go({ kind: "edit" });
    }
    if (e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "kind_not_ready") {
      setRefusedKind(e.serverMessage);
      setDraft((d) => ({ ...d, on: "off" }));
      return go({ kind: "edit" });
    }
    setError(retentionErrorLine(e));
    go(stay);
  };

  const finish = async (sentence: string) => {
    toast(sentence, "ok");
    onChanged();
    if (detail?.kind !== "slack") return onClose();
    // A Slack source's notice names its retention: a rewritten one is shown to post.
    let fresh: KnowledgeSourceDetail;
    try {
      fresh = await inspectKnowledgeSource(id, name);
    } catch {
      return onClose(); // the saved change stands; Source details shows the notice
    }
    if (!mounted.current) return;
    const notice = fresh.notice ?? "";
    if (!notice || notice === (detail.notice ?? "")) return onClose();
    setDetail(fresh);
    setDraft(draftOf(fresh));
    setChangedNotice(notice);
    go({ kind: "edit" });
  };

  const preview = async (body: SetRetentionBody, stale = false) => {
    setError(null);
    go({ kind: "previewing" });
    try {
      const out = await setSourceRetention(id, name, { ...body, dry_run: true });
      if (!mounted.current) return;
      const would = out.would_delete;
      setTyped("");
      if (would && previewDeletes(would)) go({ kind: "confirming", body, would, stale });
      else go({ kind: "quiet", body, would });
    } catch (e) {
      if (mounted.current) failed(e, { kind: "edit" });
    }
  };

  const send = async (body: SetRetentionBody, from: Step) => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRetention(id, name, body);
      if (!mounted.current) return;
      const days = body.retention_days ?? detail?.retention_days ?? 0;
      const shortened = from.kind === "confirming" ? (from.would.shortened ?? 0) : 0;
      await finish(
        days === 0 ? retentionOffToast(name) : retentionSavedToast(days, out.pending_change, source.kind, shortened),
      );
    } catch (e) {
      if (!mounted.current) return;
      // The counts moved since the preview, or a quiet change found documents to delete:
      // a new preview shows them.
      const stale = e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_stale";
      const asks = e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && from.kind === "quiet";
      if ((stale || asks) && (from.kind === "confirming" || from.kind === "quiet")) void preview(from.body, true);
      else failed(e, from);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const stop = async (change: PendingChange) => {
    setBusy(true);
    setError(null);
    try {
      // An exclusion rule's change is stopped by removing its rule.
      const said = isRuleChange(change)
        ? (await setSourceRules(id, name, { cancel_pending: change.id })).removed
        : (await setSourceRetention(id, name, { cancel_pending: change.id })).restored;
      if (!mounted.current) return;
      toast(said || `Stopped the pending deletion of ${name}.`, "ok");
      onChanged();
      moved.current = true;
      reload();
    } catch (e) {
      if (!mounted.current) return;
      // A change that applied or went in the meantime waits no more: the fields show the
      // values in force.
      if (e instanceof ApiError && (e.code === "RESOURCE_NOT_FOUND" || e.detail.reason === "change_applied")) {
        onChanged();
        moved.current = true;
        reload(retentionErrorLine(e));
      } else setError(retentionErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  // A pending change that does not read: the refusal names it, and a dry run of the values
  // in force, which writes nothing, asks for the names when no refusal gave them yet.
  const cancelUnreadable = async () => {
    setBusy(true);
    setError(null);
    try {
      let ids = changeIds;
      if (ids === null) {
        try {
          await setSourceRetention(id, name, { dry_run: true });
          ids = [];
        } catch (e) {
          ids = unreadableIds(e);
          if (ids === null) throw e;
        }
      }
      let restored = "";
      for (const changeId of ids)
        restored = (await setSourceRetention(id, name, { cancel_pending: changeId })).restored;
      if (!mounted.current) return;
      if (ids.length) toast(restored || `Cancelled the unreadable change of ${name}.`, "ok");
      else toast(PRIVACY_WORDS.noUnreadable, "info");
      onChanged();
      reload();
    } catch (e) {
      if (mounted.current) setError(retentionErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const save = () => {
    if (!detail) return;
    const body = retentionChange(detail, draft);
    if (!body) return;
    if (body.retention_days === 0) go({ kind: "turning_off" });
    else void preview(body);
  };

  const back = () => {
    setError(null);
    go({ kind: "edit" });
  };

  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v && !busy) onClose();
      }}
      title={PRIVACY_WORDS.title}
      layer={layer}
      className="w-full max-w-[600px]"
    >
      <p className="text-sm">
        <span className="font-mono">{name}</span> · {kindLabel(source.kind)}
      </p>
      {!detail && !loadError && <Loading label="Loading the source's retention" />}
      {!!loadError && (
        <div className="mt-3 space-y-2">
          <Alert
            role="alert"
            state="danger"
            text={`Couldn't read this source: ${errorLine(loadError, { read: true })}`}
          />
          <Button type="secondary" htmlType="button" onClick={() => setNonce((n) => n + 1)}>
            Try again
          </Button>
        </div>
      )}
      {detail && (
        <div className="mt-3 space-y-6">
          <section className="space-y-3">
            <SectionHeading label="Retention" level={3} id={step.kind === "edit" ? stepId : undefined} focusable />
            {changedNotice ? (
              <NoticeChanged notice={changedNotice} names={okChannelNames(detail.channels)} onDone={onClose} />
            ) : (
              <RetentionStep
                detail={detail}
                draft={draft}
                step={step}
                stepId={stepId}
                typed={typed}
                busy={busy}
                refusedKind={refusedKind}
                changeLine={
                  changeIds !== null ||
                  (detail.sync.reason === "retention_unreadable" && detail.retention_unreadable !== true)
                }
                onDraft={(next) => {
                  setError(null);
                  setRefusedKind("");
                  setDraft(next);
                }}
                onTyped={setTyped}
                onSave={save}
                onBack={back}
                onSend={(body) => void send(body, step)}
                onStop={(change) => void stop(change)}
                onCancelUnreadable={() => void cancelUnreadable()}
              />
            )}
            {error && <ErrorNote>{error}</ErrorNote>}
          </section>
          <StoreSection
            org={org}
            namespace={namespace}
            detail={detail}
            errorLine={retentionErrorLine}
            onChanged={() => {
              onChanged();
              setNonce((n) => n + 1);
            }}
            onPending={(change) => go({ kind: "waiting", change })}
          />
          {detail.rules && (
            <SourceRulesSection
              org={org}
              namespace={namespace}
              detail={{ ...detail, rules: detail.rules }}
              openAt={rulesAt}
              onWritten={() => {
                setRulesAt({ rule: "" });
                onChanged();
                reload();
              }}
            >
              {detail.kind === "slack" && (
                <OptoutField
                  org={org}
                  namespace={namespace}
                  detail={detail}
                  focus={!!openAt && "setting" in openAt}
                  onSaved={(out, reaction) => {
                    setDetail((d) => (d ? { ...d, optout_reaction: reaction, notice: out.notice ?? d.notice } : d));
                    onChanged();
                  }}
                  onDone={onClose}
                />
              )}
            </SourceRulesSection>
          )}
          {detail.secret_policy !== undefined && (
            <SecretsSection
              org={org}
              namespace={namespace}
              name={name}
              detail={detail}
              onSaved={(policy, count) => {
                setDetail((d) => (d ? { ...d, secret_policy: policy, secret_allow_pattern_count: count } : d));
                onChanged();
              }}
            />
          )}
          {detail.kind === "recording" && (
            <LinksSection
              org={org}
              namespace={namespace}
              name={name}
              on={detail.recording_links === true}
              onSet={(on) => {
                setDetail((d) => (d ? { ...d, recording_links: on } : d));
                onChanged();
              }}
            />
          )}
        </div>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}

function StepHeading({ id, children }: { id: string; children: ReactNode }) {
  return (
    <Title type="h4" size="sm" id={id} tabIndex={-1} className="wrap-anywhere">
      {children}
    </Title>
  );
}

/** The Retention section at its step. */
function RetentionStep({
  detail,
  draft,
  step,
  stepId,
  typed,
  busy,
  refusedKind,
  changeLine,
  onDraft,
  onTyped,
  onSave,
  onBack,
  onSend,
  onStop,
  onCancelUnreadable,
}: {
  detail: KnowledgeSourceDetail;
  draft: Draft;
  step: Step;
  stepId: string;
  typed: string;
  busy: boolean;
  refusedKind: string;
  changeLine: boolean;
  onDraft: (draft: Draft) => void;
  onTyped: (typed: string) => void;
  onSave: () => void;
  onBack: () => void;
  onSend: (body: SetRetentionBody) => void;
  onStop: (change: PendingChange) => void;
  onCancelUnreadable: () => void;
}) {
  const { name, kind } = detail;
  const switchHelp = useId();
  const effective = effectiveRetentionLine(detail.effective_retention);
  const days = Number(draft.days.trim()) || 0;
  const scope = allDocumentsOnly(kind) ? "all" : draft.scope;
  const actions = (children: ReactNode) => <div className="flex flex-wrap justify-end gap-2">{children}</div>;
  switch (step.kind) {
    case "previewing":
      return (
        <div id={stepId} tabIndex={-1}>
          <Loading label="Counting what this change deletes" />
        </div>
      );
    case "quiet":
      return (
        <div className="space-y-2">
          <p id={stepId} tabIndex={-1} className="text-sm">
            {quietSentence(kind, scope, days)}
          </p>
          {step.would &&
            previewSentences(step.would, kind, scope, days).map((line) => (
              <p key={line} className="text-sm">
                {line}
              </p>
            ))}
          {actions(
            <>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={onBack}>
                Cancel
              </Button>
              <Button type="primary" htmlType="button" loading={busy} onClick={() => onSend(step.body)}>
                Save
              </Button>
            </>,
          )}
        </div>
      );
    case "confirming":
      return (
        <div className="space-y-3">
          <StepHeading id={stepId}>
            Apply retention to <span className="font-mono">{name}</span>?
          </StepHeading>
          {step.stale && <Alert state="warning" text={PRIVACY_WORDS.stale} />}
          {previewSentences(step.would, kind, scope, days).map((line) => (
            <p key={line} className="text-sm">
              {line}
            </p>
          ))}
          <TextField
            label={
              <>
                Type <span className="font-mono">{name}</span> to confirm
              </>
            }
            value={typed}
            autoComplete="off"
            onChange={onTyped}
          />
          {actions(
            <>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={onBack}>
                Cancel
              </Button>
              <Button
                type="danger"
                htmlType="button"
                loading={busy}
                disabled={typed.trim() !== name}
                onClick={() =>
                  onSend({ ...step.body, confirm: typed.trim(), preview_sha256: step.would.preview_sha256 })
                }
              >
                {PRIVACY_WORDS.deleteAndSave}
              </Button>
            </>,
          )}
        </div>
      );
    case "turning_off":
      return (
        <div className="space-y-3">
          <StepHeading id={stepId}>
            Turn off automatic deletion for <span className="font-mono">{name}</span>?
          </StepHeading>
          <p className="text-sm">{keptWithoutRetention(kind, detail.follow_store === true)}</p>
          {effective && <p className="text-sm text-text-muted">{effective}</p>}
          {actions(
            <>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={onBack}>
                Cancel
              </Button>
              {/* It deletes nothing: primary, not danger. */}
              <Button type="primary" htmlType="button" loading={busy} onClick={() => onSend({ retention_days: 0 })}>
                {PRIVACY_WORDS.turnOff}
              </Button>
            </>,
          )}
        </div>
      );
    case "waiting":
      return (
        <div className="space-y-3">
          <p id={stepId} tabIndex={-1} className="text-sm">
            {waitingLine(step.change, kind)}
          </p>
          {actions(
            <>
              <CancelButton label={KEEP_PENDING} disabled={busy} />
              <Button type="primary" htmlType="button" loading={busy} onClick={() => onStop(step.change)}>
                {STOP_DELETION}
              </Button>
            </>,
          )}
        </div>
      );
    case "edit":
      break;
  }
  const unreadable = detail.retention_unreadable === true;
  // A kind this build applies no retention to: the switch stays off, with why.
  const notReady = retentionNotReady(kind) || refusedKind;
  const change = retentionChange(detail, draft);
  return (
    <div className="space-y-3">
      {changeLine && (
        <div className="space-y-2">
          <Alert state="warning" text={PRIVACY_WORDS.changeUnreadable} />
          <Button type="secondary" htmlType="button" loading={busy} onClick={onCancelUnreadable}>
            {PRIVACY_WORDS.cancelUnreadable}
          </Button>
        </div>
      )}
      {unreadable ? (
        <>
          <Alert state="warning" text={PRIVACY_WORDS.unreadable} />
          <ChoiceGroup
            label={PRIVACY_WORDS.deleteAutomatically}
            inline
            value={draft.on}
            onChange={(on) => onDraft({ ...draft, on })}
            options={[
              { value: "on", label: "On", disabled: !!notReady, hint: notReady || undefined },
              { value: "off", label: "Off" },
            ]}
          />
        </>
      ) : (
        <div>
          <Switch
            label={PRIVACY_WORDS.deleteAutomatically}
            checked={draft.on === "on"}
            disabled={!!notReady && draft.on !== "on"}
            onCheckedChange={(on) => onDraft({ ...draft, on: on === true ? "on" : "off" })}
            aria-describedby={notReady ? switchHelp : undefined}
          />
          {notReady && (
            <p id={switchHelp} className="mt-1 text-xs text-text-muted">
              {notReady}
            </p>
          )}
        </div>
      )}
      {draft.on === "on" && (
        <RetentionFields
          kind={kind}
          days={draft.days}
          scope={scope}
          onDays={(v) => onDraft({ ...draft, days: v })}
          onScope={(v) => onDraft({ ...draft, scope: v })}
        />
      )}
      {effective && <p className="text-xs text-text-muted">{effective}</p>}
      {actions(
        <Button type="primary" htmlType="button" disabled={!change || busy} onClick={onSave}>
          Save
        </Button>,
      )}
    </div>
  );
}

/** The source's secret policy and allow patterns. The server never answers the patterns,
 *  so the field replaces them: empty keeps the stored ones unless the person clears them. */
function SecretsSection({
  org,
  namespace,
  name,
  detail,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  detail: KnowledgeSourceDetail;
  onSaved: (policy: SecretPolicy, count: number) => void;
}) {
  const mounted = useMounted();
  const saved = (detail.secret_policy ?? "") as SecretPolicy;
  const count = detail.secret_allow_pattern_count ?? 0;
  const [policy, setPolicy] = useState<SecretPolicy>(saved);
  const [patterns, setPatterns] = useState("");
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const typed = allowPatterns(patterns);
  const sendPatterns = clear || typed.length > 0;
  const save = async () => {
    setBusy(true);
    setError(null);
    const changes: KnowledgeSourceUpdateChanges = { secret_policy: policy };
    if (sendPatterns) changes.secret_allow_patterns = clear ? [] : typed;
    try {
      const out = await updateKnowledgeSource({ org, namespace }, name, changes);
      if (!mounted.current) return;
      requireApplied("knowledge.source.update", out, Object.keys(changes), {
        governance: true,
        labels: SOURCE_FIELD_LABELS,
      });
      setPatterns("");
      setClear(false);
      toast(`Secret policy of ${name} saved`, "ok");
      onSaved(policy, sendPatterns ? (clear ? 0 : typed.length) : count);
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof NotAppliedError) setError(e.message);
      else if (e instanceof ApiError && e.code === "AUTH_INSUFFICIENT") setError(PRIVACY_WORDS.adminOnly);
      else setError(retentionErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <section className="space-y-3">
      <SectionHeading label="Secrets" level={3} />
      <ChoiceGroup
        label="A credential-shaped value in a document"
        value={policy}
        onChange={setPolicy}
        options={SECRET_POLICY_OPTIONS}
        disabled={busy}
      />
      <TextAreaField
        label={
          count
            ? `Allow patterns: ${count} kept. New patterns, one per line, replace them`
            : "Allow patterns, one per line"
        }
        value={patterns}
        onChange={(v) => {
          setPatterns(v);
          setClear(false);
        }}
        readOnly={busy}
        rows={3}
      />
      {count > 0 && (
        <Switch
          label="Clear the allow patterns"
          checked={clear}
          disabled={busy || typed.length > 0}
          onCheckedChange={(v) => setClear(v === true)}
        />
      )}
      <div className="flex justify-end">
        <Button
          type="primary"
          htmlType="button"
          loading={busy}
          disabled={policy === saved && !sendPatterns}
          onClick={() => void save()}
        >
          Save secret policy
        </Button>
      </div>
      {error && <ErrorNote>{error}</ErrorNote>}
    </section>
  );
}

/** A Zoom source's recording links: off at once, on once the person types the source's
 *  name under the count of transcripts whose citations gain a link. */
function LinksSection({
  org,
  namespace,
  name,
  on,
  onSet,
}: {
  org: string;
  namespace: string;
  name: string;
  on: boolean;
  onSet: (on: boolean) => void;
}) {
  const mounted = useMounted();
  const helpId = useId();
  const askId = useId();
  // The transcripts the server counted when it asked for the name; null before it asked.
  const [asked, setAsked] = useState<number | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (asked !== null) document.getElementById(askId)?.focus();
  }, [asked, askId]);
  const set = async (next: boolean, confirm = "") => {
    setBusy(true);
    setError(null);
    try {
      const out = await updateKnowledgeSource(
        { org, namespace },
        name,
        confirm ? { recording_links: next, confirm } : { recording_links: next },
      );
      if (!mounted.current) return;
      // A replica a release behind names the field it did not apply: the typed name stays.
      // The line names the setting alone: `confirm` only guards it.
      requireApplied("knowledge.source.update", out, ["recording_links"], {
        governance: true,
        labels: SOURCE_FIELD_LABELS,
      });
      setAsked(null);
      setTyped("");
      toast(linksToast(name, next), "ok");
      onSet(next);
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof NotAppliedError) setError(e.message);
      else if (e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && next && !confirm) {
        setTyped("");
        setAsked(typeof e.detail.transcripts === "number" ? e.detail.transcripts : 0);
      } else if (e instanceof ApiError && e.code === "BAD_KIND") setError(PRIVACY_WORDS.linksUnsupported);
      else if (e instanceof ApiError && e.code === "AUTH_INSUFFICIENT") setError(PRIVACY_WORDS.linksAdminOnly);
      else setError(retentionErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <section className="space-y-3">
      <SectionHeading label="Links" level={3} />
      <div>
        <Switch
          label={RECORDING_LINKS_LABEL}
          checked={on}
          disabled={busy || asked !== null}
          onCheckedChange={(v) => void set(v === true)}
          aria-describedby={helpId}
        />
        <p id={helpId} className="mt-1 text-xs text-text-muted">
          {RECORDING_LINKS_HELP}
        </p>
      </div>
      {asked !== null && (
        <div className="space-y-3">
          <StepHeading id={askId}>
            Turn on recording links for <span className="font-mono">{name}</span>?
          </StepHeading>
          <p className="text-sm">{linksConfirmLine(asked)}</p>
          <TextField
            label={
              <>
                Type <span className="font-mono">{name}</span> to confirm
              </>
            }
            value={typed}
            autoComplete="off"
            onChange={setTyped}
          />
          <div className="flex flex-wrap justify-end gap-2">
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy}
              onClick={() => {
                setAsked(null);
                setError(null);
              }}
            >
              Cancel
            </Button>
            <Button
              type="primary"
              htmlType="button"
              loading={busy}
              disabled={typed.trim() !== name}
              onClick={() => void set(true, typed.trim())}
            >
              {PRIVACY_WORDS.turnOnLinks}
            </Button>
          </div>
        </div>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </section>
  );
}

/** A Slack source's opt-out reaction, the last field of Exclusion rules: cleared at once,
 *  a new name set once the person types the source's name under the count of documents
 *  the source holds, since Loom cannot count the threads with the reaction before it reads
 *  Slack. A change that rewrote the notice shows the new text to post. */
function OptoutField({
  org,
  namespace,
  detail,
  focus,
  onSaved,
  onDone,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** Opened from Source details' Open the setting: the field takes the focus. */
  focus: boolean;
  /** The server took the reaction it answered. */
  onSaved: (out: KnowledgeSourceUpdateResult, reaction: string) => void;
  /** Done under a rewritten notice: the dialog closes. */
  onDone: () => void;
}) {
  const { name } = detail;
  const mounted = useMounted();
  const helpId = useId();
  const scopeId = useId();
  const askId = useId();
  const field = useRef<HTMLDivElement>(null);
  const [value, setValue] = useState(detail.optout_reaction ?? "");
  // The reaction the server asked the name for, and the documents it counted.
  const [asked, setAsked] = useState<{ reaction: string; documents: number } | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scopeMissing, setScopeMissing] = useState(false);
  const [cleared, setCleared] = useState(false);
  const [notice, setNotice] = useState("");
  useEffect(() => {
    if (!focus) return;
    const input = field.current?.querySelector("input");
    input?.scrollIntoView?.({ block: "nearest" });
    input?.focus();
  }, [focus]);
  useEffect(() => {
    if (asked) document.getElementById(askId)?.focus();
  }, [asked, askId]);
  const reaction = optoutName(value);
  const saved = detail.optout_reaction ?? "";
  const save = async (next: string, confirm = "") => {
    setBusy(true);
    setError(null);
    setScopeMissing(false);
    setCleared(false);
    try {
      const out = await updateKnowledgeSource(
        { org, namespace },
        name,
        confirm ? { optout_reaction: next, confirm } : { optout_reaction: next },
      );
      if (!mounted.current) return;
      // A replica a release behind names the field it did not apply: the field and the
      // typed name stay. The line names the setting alone: `confirm` only guards it.
      requireApplied("knowledge.source.update", out, ["optout_reaction"], {
        governance: true,
        labels: SOURCE_FIELD_LABELS,
      });
      setAsked(null);
      setTyped("");
      setValue(next);
      if (next) toast(`Set the opt-out reaction of ${name} to :${next}:.`, "ok");
      else setCleared(true);
      const text = out.notice ?? "";
      if (text && text !== (detail.notice ?? "")) setNotice(text);
      onSaved(out, next);
    } catch (e) {
      if (!mounted.current) return;
      // The server's message is never shown for the name it asks: the step words it.
      if (e instanceof NotAppliedError) setError(e.message);
      else if (e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && next && !confirm) {
        setTyped("");
        setAsked({
          reaction: next,
          documents: typeof e.detail.documents === "number" ? e.detail.documents : 0,
        });
      } else if (e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "scope_missing") {
        setAsked(null);
        setScopeMissing(true);
      } else if (e instanceof ApiError && e.code === "AUTH_INSUFFICIENT") setError(PRIVACY_WORDS.adminOnly);
      else setError(retentionErrorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  if (notice)
    return (
      <div className="space-y-2">
        {cleared && <p className="text-sm">{OPTOUT_WORDS.cleared}</p>}
        <NoticeChanged notice={notice} names={okChannelNames(detail.channels)} onDone={onDone} />
      </div>
    );
  return (
    <div className="space-y-3">
      <div ref={field}>
        <TextField
          label={OPTOUT_WORDS.label}
          value={value}
          placeholder={OPTOUT_WORDS.placeholder}
          autoComplete="off"
          disabled={busy || asked !== null}
          onChange={(v) => {
            setValue(v);
            setError(null);
            setScopeMissing(false);
            setCleared(false);
          }}
          aria-describedby={scopeMissing ? `${helpId} ${scopeId}` : helpId}
        />
        <p id={helpId} className="mt-1 text-xs text-text-muted">
          {OPTOUT_WORDS.help}
        </p>
        {scopeMissing && (
          <p id={scopeId} className="mt-1 text-xs text-danger">
            {OPTOUT_WORDS.scope}
          </p>
        )}
      </div>
      {cleared && (
        <p role="status" className="text-sm">
          {OPTOUT_WORDS.cleared}
        </p>
      )}
      {asked ? (
        <div className="space-y-3">
          <StepHeading id={askId}>{optoutConfirmTitle(asked.reaction)}</StepHeading>
          <p className="text-sm">{optoutConfirmBody(asked.reaction, asked.documents)}</p>
          <TextField
            label={
              <>
                Type <span className="font-mono">{name}</span> to confirm
              </>
            }
            value={typed}
            autoComplete="off"
            onChange={setTyped}
          />
          <div className="flex flex-wrap justify-end gap-2">
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy}
              onClick={() => {
                setAsked(null);
                setError(null);
              }}
            >
              Cancel
            </Button>
            <Button
              type="danger"
              htmlType="button"
              loading={busy}
              disabled={typed.trim() !== name}
              onClick={() => void save(asked.reaction, typed.trim())}
            >
              {OPTOUT_WORDS.set}
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            type="secondary"
            htmlType="button"
            loading={busy}
            disabled={busy || reaction === saved}
            onClick={() => void save(reaction)}
          >
            {OPTOUT_WORDS.save}
          </Button>
        </div>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </div>
  );
}
