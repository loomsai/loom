/**
 * Privacy and retention…'s store deletions: a Zoom source's switch **Delete transcripts Zoom
 * has deleted**, turned on in two steps (a Zoom check that runs on its own, then a review of
 * what it found, confirmed with the source's name), and for a kind that always removes what
 * its store deleted, the line that says so.
 */
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Title } from "@clickhouse/click-ui/Title";
import { inspectKnowledgeSource, setSourceRetention } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Loading, SectionHeading } from "../components/ui";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  type KnowledgeSourceDetail,
  type PendingChange,
  PRIVACY_WORDS,
  previewDeletes,
  previewSentences,
  STORE_FIELD_LABELS,
  STORE_WORDS,
  type StoreCheck,
  startedStoreCheck,
  storeAlwaysLine,
  storeCheckIntro,
  storeMissingLine,
  storeUsableLine,
  type WouldDelete,
} from "../lib/knowledgeSources";
import { requireApplied } from "../lib/notApplied";
import { ErrorNote } from "./TaskDialogFrame";

/** How often an open dialog reads a running check again. */
export const CHECK_POLL_MS = 10_000;

/** The switch's write as an older server answered it: a NotAppliedError when it names
 *  `follow_store` as ignored. The switch deletes transcripts, so the line is a failure. */
const followApplied = <T extends { ignored_args?: string[] | null }>(out: T) =>
  requireApplied("knowledge.source.set_retention", out, ["follow_store"], {
    governance: true,
    labels: STORE_FIELD_LABELS,
  });

type StoreStep =
  | { kind: "idle" }
  | { kind: "previewing" }
  | { kind: "confirming"; would: WouldDelete }
  | { kind: "quiet"; would: WouldDelete | null };

/** The transcripts Loom holds, when the read says: the last check's count, else the
 *  documents an answer lists when it lists fewer than its bound. */
function heldCount(detail: KnowledgeSourceDetail, check: StoreCheck | null): number {
  if (check && check.total > 0) return check.total;
  const listed = detail.documents?.length ?? 0;
  return listed < 200 ? listed : 0;
}

export function StoreSection({
  org,
  namespace,
  detail,
  errorLine,
  onChanged,
  onPending,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** A refused call in words (`retentionErrorLine`). */
  errorLine: (e: unknown) => string;
  /** The server took a change: the list and the dialog read the source again. */
  onChanged: () => void;
  /** A refusal named a pending change: the retention section shows it. */
  onPending: (change: PendingChange) => void;
}) {
  const { name, kind } = detail;
  const id = { org, namespace };
  const mounted = useMounted();
  const helpId = useId();
  const stepId = useId();
  const [check, setCheck] = useState<StoreCheck | null>(detail.store_check ?? null);
  const [following, setFollowing] = useState(detail.follow_store === true);
  // The switch was turned on: the steps show under it until the change is saved. A check
  // under way or done opens them at once, so the dialog shows where it stands.
  const [opened, setOpened] = useState(() => {
    const at = detail.store_check?.state;
    return detail.follow_store !== true && (at === "running" || at === "done");
  });
  const [step, setStep] = useState<StoreStep>({ kind: "idle" });
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const moved = useRef(false);

  useEffect(() => {
    setCheck(detail.store_check ?? null);
    setFollowing(detail.follow_store === true);
  }, [detail]);
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    document.getElementById(stepId)?.focus();
  }, [step, stepId]);
  const go = (next: StoreStep) => {
    moved.current = true;
    setStep(next);
  };

  // A running check is read again while the dialog is open.
  const running = check?.state === "running";
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => {
      inspectKnowledgeSource(id, name).then(
        (d) => {
          if (!mounted.current) return;
          setCheck(d.store_check ?? null);
          setFollowing(d.follow_store === true);
        },
        () => undefined, // the next tick reads again
      );
    }, CHECK_POLL_MS);
    return () => clearInterval(timer);
  }, [running, org, namespace, name]);

  const always = storeAlwaysLine(kind);
  if (kind !== "recording")
    return always ? (
      <section className="space-y-2">
        <SectionHeading label="Deleted at the store" level={3} />
        <p className="text-sm">{always}</p>
      </section>
    ) : null;

  const refused = (e: unknown) => {
    if (e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "change_pending") {
      const change = e.detail.pending_change;
      if (change && typeof change === "object") onPending(change as unknown as PendingChange);
    }
    if (e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "store_check_required") {
      const sent = e.detail.store_check;
      if (sent && typeof sent === "object") setCheck(sent as unknown as StoreCheck);
      setError(STORE_WORDS.required);
      go({ kind: "idle" });
      return;
    }
    setError(errorLine(e));
  };

  const startCheck = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRetention(id, name, { start_store_check: true });
      if (!mounted.current) return;
      setCheck(startedStoreCheck(out));
      onChanged();
    } catch (e) {
      if (mounted.current) refused(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const review = async () => {
    setError(null);
    go({ kind: "previewing" });
    try {
      const out = followApplied(await setSourceRetention(id, name, { follow_store: true, dry_run: true }));
      if (!mounted.current) return;
      if (out.store_check) setCheck(out.store_check);
      const would = out.would_delete;
      setTyped("");
      if (!would) go({ kind: "idle" });
      else if (previewDeletes(would)) go({ kind: "confirming", would });
      else go({ kind: "quiet", would });
    } catch (e) {
      if (!mounted.current) return;
      refused(e);
      go({ kind: "idle" });
    }
  };

  const turnOn = async (confirm?: { typed: string; sha: string }) => {
    setBusy(true);
    setError(null);
    try {
      const out = await setSourceRetention(id, name, {
        follow_store: true,
        ...(confirm ? { confirm: confirm.typed, preview_sha256: confirm.sha } : {}),
      });
      if (!mounted.current) return;
      // An older server's answer keeps the confirm step open, with the name typed.
      followApplied(out);
      const change = out.pending_change;
      toast(
        change && out.changed
          ? `${change.documents.toLocaleString("en-US")} transcripts Zoom deleted will be deleted from ${name} in 1 hour.`
          : `${name} now deletes the transcripts Zoom has deleted.`,
        "ok",
      );
      setOpened(false);
      go({ kind: "idle" });
      onChanged();
    } catch (e) {
      if (!mounted.current) return;
      const stale = e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_stale";
      if (stale) void review();
      else refused(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const turnOff = async () => {
    setBusy(true);
    setError(null);
    try {
      followApplied(await setSourceRetention(id, name, { follow_store: false }));
      if (!mounted.current) return;
      setFollowing(false);
      toast(`${name} keeps transcripts Zoom deleted.`, "ok");
      onChanged();
    } catch (e) {
      if (mounted.current) refused(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const state = check?.state ?? "none";
  const actions = (children: ReactNode) => <div className="flex flex-wrap justify-end gap-2">{children}</div>;
  return (
    <section className="space-y-3">
      <SectionHeading label="Deleted at Zoom" level={3} />
      <div>
        <Switch
          label={STORE_WORDS.label}
          checked={following || opened}
          disabled={busy || detail.retention_unreadable === true}
          onCheckedChange={(v) => {
            setError(null);
            if (v === true) {
              setOpened(true);
              go({ kind: "idle" });
            } else if (following) void turnOff();
            else setOpened(false);
          }}
          aria-describedby={helpId}
        />
        <p id={helpId} className="mt-1 text-xs text-text-muted">
          {STORE_WORDS.help}
        </p>
      </div>
      {opened && !following && step.kind === "previewing" && (
        <div id={stepId} tabIndex={-1}>
          <Loading label="Counting what Zoom deleted" />
        </div>
      )}
      {opened && !following && step.kind === "confirming" && (
        <div className="space-y-3">
          <Title type="h4" size="sm" id={stepId} tabIndex={-1} className="wrap-anywhere">
            Delete the transcripts Zoom deleted from <span className="font-mono">{name}</span>?
          </Title>
          {check && <p className="text-sm">{storeMissingLine(check)}</p>}
          {previewSentences(step.would, kind, "all", 0, true).map((line) => (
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
            onChange={setTyped}
          />
          {actions(
            <>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => go({ kind: "idle" })}>
                Cancel
              </Button>
              <Button
                type="danger"
                htmlType="button"
                loading={busy}
                disabled={typed.trim() !== name}
                onClick={() => void turnOn({ typed: typed.trim(), sha: step.would.preview_sha256 })}
              >
                {PRIVACY_WORDS.deleteAndSave}
              </Button>
            </>,
          )}
        </div>
      )}
      {opened && !following && step.kind === "quiet" && (
        <div className="space-y-2">
          <p id={stepId} tabIndex={-1} className="text-sm">
            Loom holds none of the transcripts this check found Zoom deleted: turning this on deletes nothing now.
          </p>
          {actions(
            <>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => go({ kind: "idle" })}>
                Cancel
              </Button>
              <Button type="primary" htmlType="button" loading={busy} onClick={() => void turnOn()}>
                {STORE_WORDS.turnOn}
              </Button>
            </>,
          )}
        </div>
      )}
      {opened && !following && step.kind === "idle" && (
        <div className="space-y-2" id={stepId} tabIndex={-1}>
          {state === "running" && check ? (
            <p className="text-sm" aria-live="polite">
              Checked {check.checked.toLocaleString("en-US")} of {check.total.toLocaleString("en-US")}.
            </p>
          ) : state === "done" && check ? (
            <>
              <p className="text-sm">
                {storeMissingLine(check)} {storeUsableLine(check)}
              </p>
              {actions(
                <Button type="primary" htmlType="button" disabled={busy} onClick={() => void review()}>
                  {STORE_WORDS.review}
                </Button>,
              )}
            </>
          ) : (
            <>
              {storeCheckIntro(check, heldCount(detail, check)).map((line) => (
                <p key={line} className="text-sm">
                  {line}
                </p>
              ))}
              {actions(
                <Button type="primary" htmlType="button" loading={busy} onClick={() => void startCheck()}>
                  {STORE_WORDS.checkNow}
                </Button>,
              )}
            </>
          )}
        </div>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </section>
  );
}
