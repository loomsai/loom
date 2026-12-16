/**
 * Privacy and retention… of one source whose copies live in its namespace, for a namespace
 * admin: its retention, previewed and confirmed with the source's name when it deletes
 * stored documents, and a Zoom source's recording links, confirmed with the name when they
 * turn on. It reads the source as it opens, so it never edits a list row's older values.
 * Loaded on first use, behind `lazy()`.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Title } from "@clickhouse/click-ui/Title";
import {
  inspectKnowledgeSource,
  setSourceRetention,
  updateKnowledgeSource,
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
  effectiveRetentionLine,
  keptWithoutRetention,
  KEEP_PENDING,
  kindLabel,
  linksConfirmLine,
  linksToast,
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
  STOP_DELETION,
  waitingLine,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
  type PendingChange,
  type RetentionScope,
  type WouldDelete,
} from "../lib/knowledgeSources";
import { notApplied } from "../lib/notApplied";
import { RetentionFields } from "./RetentionFields";
import { CancelButton, ErrorNote } from "./TaskDialogFrame";

/** The `retry_after_s` of the server's controls fleet gate (`require_controls_fleet`). */
const FLEET_WAIT_S = 30;

/** A refused retention call in words, by its code and `detail.reason`; the server's own
 *  words for a refusal of the settings, and the usual sentence for anything else. */
export function retentionErrorLine(e: unknown): string {
  if (e instanceof ApiError) {
    const reason = e.detail.reason;
    if (e.code === "AUTH_INSUFFICIENT") return PRIVACY_WORDS.retentionAdminOnly;
    // The fleet gate asks for 30 s; a busy lease or ClickHouse pool asks for less and reads
    // as Loom being busy.
    if (e.code === "OVERLOADED" && e.detail.retry_after_s === FLEET_WAIT_S) return PRIVACY_WORDS.fleet;
    if (e.code === "PRECONDITION_FAILED" && reason === "preview_stale") return PRIVACY_WORDS.stale;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_applied") return PRIVACY_WORDS.applied;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_unreadable") return PRIVACY_WORDS.changeUnreadable;
    if (e.code === "CONFIRM_REQUIRED") return PRIVACY_WORDS.typeName;
    if (e.code === "HOLDS_UNREADABLE") return PRIVACY_WORDS.holds;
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
  onChanged,
  onClose,
}: {
  org: string;
  namespace: string;
  source: Pick<KnowledgeSource, "name" | "kind">;
  /** `confirm` when it opens over Source details. */
  layer?: "dialog" | "confirm";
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

  const finish = (sentence: string) => {
    toast(sentence, "ok");
    onChanged();
    onClose();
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
      finish(days === 0 ? retentionOffToast(name) : retentionSavedToast(days, out.pending_change));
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
      const out = await setSourceRetention(id, name, { cancel_pending: change.id });
      if (!mounted.current) return;
      toast(out.restored || `Stopped the pending deletion of ${name}.`, "ok");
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
            {error && <ErrorNote>{error}</ErrorNote>}
          </section>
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
          <p className="text-sm">{keptWithoutRetention(kind)}</p>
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
            {waitingLine(step.change)}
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
      // A replica a release behind names the field it did not apply.
      if (notApplied(out, ["recording_links"]).length) {
        setError(PRIVACY_WORDS.linksUnsupported);
        return;
      }
      setAsked(null);
      setTyped("");
      toast(linksToast(name, next), "ok");
      onSet(next);
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.code === "CONFIRM_REQUIRED" && next && !confirm) {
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
