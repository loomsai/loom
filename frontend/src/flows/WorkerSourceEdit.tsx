/**
 * Editing the selection of a registered worker source, from its row in the Sources list.
 * The dialog reads the source as the server answers its owner, takes the resource ids one a
 * line or picked from the account's list, and sends everything else back as it was
 * answered. Nothing is saved without a preview of exactly the selection shown: the
 * preview's counts, its copies sentence and its team sentence are the server's, and a save
 * sends the previewed request again with the preview's proof. The ids stay in this
 * component's state. Loaded on first use, behind `lazy()`.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  inspectKnowledgeSource,
  previewWorkerSource,
  registerWorkerSource,
  type WorkerAccountIds,
  type WorkerSourcePreview,
  type WorkerSourceSetupBody,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { fieldError, Loading, MetaList, MetaRow } from "../components/ui";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  accessRuleWords,
  copiesWords,
  workerModeWords,
  type KnowledgeSourceDetail,
  type PlaceNoun,
} from "../lib/knowledgeSources";
import { workerStatusWords } from "../lib/workerStatusWords";
import { DialogFrame, ErrorNote } from "./TaskDialogFrame";
import { WorkerResourcePicker } from "./WorkerResourcePicker";

// The most resources the server takes in one selection. The checks made here (this bound, a
// repeated id, an empty list) only save a round trip the server would refuse.
const MAX_RESOURCES = 240;

const CHECKING = "Checking access to each resource. This can take a few minutes for a large selection.";
const UNREADABLE = "The selection could not be read. Try again.";
// Every request here names the source it replaces, so a held name, or a preview that
// carries no change, is the answer of a replica that does not read that field yet.
const UPGRADING = "This server is being upgraded: try again.";
const SELECTION_ONLY =
  "Only the selection changes here: to change the mode, interval, connection or team access, retire the source and register it again.";

/** What the server answered the source's owner: the request a replacement sends back
 *  unchanged but for its selection, the stored ids in their order, and how it reads. */
interface Held {
  setup: Omit<WorkerSourceSetupBody, "selection"> & { replaces: string };
  ids: string[];
  mode: string;
  copy: string;
}

type Read =
  | { kind: "loading" }
  | { kind: "ready"; held: Held }
  | { kind: "unreadable" }
  | { kind: "failed"; error: string };

/** A preview the server answered `ok` for a replacement, with the request it was made for:
 *  a save sends that request again, never one built from the field. */
interface Shown {
  setup: WorkerSourceSetupBody;
  fingerprint: string;
  evidence: string;
  /** Unix seconds after which the server refuses the proof; null when it named none. */
  expiresAt: number | null;
  lines: string[];
}

/** Null when the answer lacks a field a replacement needs: another replica answered, or
 *  the caller is no longer the owner. */
function heldOf(detail: KnowledgeSourceDetail, noun: PlaceNoun): Held | null {
  const w = detail.worker;
  if (
    !w ||
    !Array.isArray(w.resources) ||
    !w.source_id ||
    !w.worker_id ||
    !w.profile_digest ||
    !w.connection_id ||
    typeof w.team_access !== "boolean"
  )
    return null;
  return {
    setup: {
      name: detail.name,
      worker_id: w.worker_id,
      profile_digest: w.profile_digest,
      connection_id: w.connection_id,
      mode: w.mode,
      interval_seconds: w.interval_seconds ?? null,
      team_access: w.team_access,
      replaces: w.source_id,
    },
    ids: w.resources,
    // The mode alone: whether a copy is kept has its own line.
    mode: workerModeWords({ ...detail, access_rule: null }) || w.mode,
    copy: accessRuleWords(detail.access_rule, noun, true).copy,
  };
}

/** The ids the field holds: one a line, surrounding space trimmed, blank lines dropped. */
function idsOf(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

/** What is wrong with a selection the server would refuse whole; "" when nothing is. */
export function resourceProblem(ids: string[]): string {
  if (ids.length === 0) return "List at least one resource id.";
  if (ids.length > MAX_RESOURCES) return `A source reads at most ${MAX_RESOURCES} resources: this lists ${ids.length}.`;
  const seen = new Set<string>();
  for (const id of ids) {
    if (seen.has(id)) return `${id} is listed more than once.`;
    seen.add(id);
  }
  return "";
}

/** How many stored copies a replacement removes, in the server's count. */
function retiringWords(retiring: number): string {
  if (retiring === 0) return "No stored copy is removed.";
  return retiring === 1 ? "1 stored copy will be removed." : `${retiring} stored copies will be removed.`;
}

/** An `ok` answer as the preview the dialog holds; null when it carries no proof or no
 *  change, which is no preview of this replacement. */
function shownOf(setup: WorkerSourceSetupBody, out: WorkerSourcePreview): Shown | null {
  const { adds, removes, keeps, retiring, fingerprint, evidence } = out;
  if (out.status !== "ok" || !fingerprint || !evidence) return null;
  if (typeof adds !== "number" || typeof removes !== "number" || typeof keeps !== "number") return null;
  const copies = typeof retiring === "number" ? retiringWords(retiring) : "";
  return {
    setup,
    fingerprint,
    evidence,
    expiresAt: typeof out.expires_at === "number" ? out.expires_at : null,
    lines: [
      `Adds ${adds}, removes ${removes}, keeps ${keeps}.`,
      copies,
      out.disclosure ?? "",
      out.team_links_end ? "Members who linked this source must link it again." : "",
    ].filter(Boolean),
  };
}

/** The lines for an answer that saved or previewed nothing; a word this dashboard does not
 *  know is shown as sent. */
function refusalLines(status: string): string[] {
  if (status === "name_taken" || status === "ok") return [UPGRADING];
  return status === "denied" ? [workerStatusWords(status), SELECTION_ONLY] : [workerStatusWords(status)];
}

/** Whether the clock passed `expiresAt`, Unix seconds; null never expires. */
export const expired = (expiresAt: number | null) => expiresAt !== null && Date.now() >= expiresAt * 1000;

/** Checks each second whether the clock passed `expiresAt` and calls `onExpire` when it
 *  has: the dialog that holds the preview discards it there. A save checks `expired`
 *  itself, for a click that lands before the timer ran. */
export function usePreviewExpiry(expiresAt: number | null, onExpire: () => void): void {
  const expire = useRef(onExpire);
  expire.current = onExpire;
  useEffect(() => {
    if (expiresAt === null) return;
    const timer = setInterval(() => {
      if (expired(expiresAt)) expire.current();
    }, 1000);
    return () => clearInterval(timer);
  }, [expiresAt]);
}

/**
 * A worker source's selection as one list of ids, shown twice: as lines to type in, and as
 * ticks in the account's list. Either changes the dialog's list, which is what its preview
 * sends.
 */
export function WorkerResourceField({
  org,
  namespace,
  account,
  ids,
  onChange,
  disabled = false,
  problem = "",
  hint = "",
}: {
  org: string;
  namespace: string;
  /** The person's own account the dialog previews with. */
  account: WorkerAccountIds;
  /** The dialog's selection, in order. */
  ids: string[];
  onChange: (ids: string[]) => void;
  /** The dialog is checking or saving the selection. */
  disabled?: boolean;
  /** What is wrong with the selection; "" when nothing is. */
  problem?: string;
  /** A line under the field while nothing is wrong with it. */
  hint?: string;
}) {
  const hintId = useId();
  // What is typed is kept while it names the dialog's ids: a blank line, or a space before
  // an id, is not an id yet. A tick, or a selection the dialog reads, writes the lines anew.
  const [text, setText] = useState("");
  const typed = idsOf(text);
  const shown = typed.length === ids.length && typed.every((id, n) => id === ids[n]) ? text : ids.join("\n");
  return (
    <div className="space-y-2">
      <div>
        <TextAreaField
          label="Resource ids"
          rows={10}
          spellCheck={false}
          value={shown}
          onChange={(value: string) => {
            setText(value);
            onChange(idsOf(value));
          }}
          disabled={disabled}
          {...(problem ? fieldError(hintId, problem) : hint ? { "aria-describedby": hintId } : {})}
        />
        {!problem && hint && (
          <p id={hintId} className="mt-1 text-xs text-text-muted">
            {hint}
          </p>
        )}
      </div>
      <WorkerResourcePicker
        org={org}
        namespace={namespace}
        account={account}
        picked={ids}
        onChange={onChange}
        max={MAX_RESOURCES}
        disabled={disabled}
      />
    </div>
  );
}

export function WorkerSourceEditDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  noun,
  onSaved,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** The registered worker source's name. */
  name: string;
  /** What the copy calls the place the source lives on. */
  noun: PlaceNoun;
  /** The server saved the selection: the list is read again. */
  onSaved: () => void;
}) {
  const mounted = useMounted();
  const [nonce, setNonce] = useState(0);
  const [read, setRead] = useState<Read>({ kind: "loading" });
  // The one selection: the field shows it as lines, the picker as ticks, the preview sends it.
  const [ids, setIds] = useState<string[]>([]);
  const [phase, setPhase] = useState<"idle" | "checking" | "saving">("idle");
  const [shown, setShown] = useState<Shown | null>(null);
  // Why the last preview or save changed nothing, or how a call failed.
  const [refused, setRefused] = useState<string[]>([]);
  // The preview in flight, for Cancel and for a dialog closed under it.
  const check = useRef<AbortController | null>(null);
  useEffect(() => () => check.current?.abort(), []);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const detail = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        const held = heldOf(detail, noun);
        if (held) setIds(held.ids);
        setRead(held ? { kind: "ready", held } : { kind: "unreadable" });
      } catch (e) {
        if (live()) setRead({ kind: "failed", error: humanizeError(e, { read: true }) });
      }
    },
    [org, namespace, name, noun, nonce],
  );

  // A preview past its expiry is discarded, never sent to learn that it is stale.
  const expire = () => {
    setShown(null);
    setRefused([workerStatusWords("stale")]);
  };
  usePreviewExpiry(shown?.expiresAt ?? null, expire);

  const held = read.kind === "ready" ? read.held : null;
  const problem = held ? resourceProblem(ids) : "";
  const unchanged = !!held && ids.length === held.ids.length && ids.every((id, n) => id === held.ids[n]);
  const previewable = !!held && phase === "idle" && !problem && !unchanged;

  const edit = (next: string[]) => {
    setIds(next);
    // The preview was of another selection than the one now shown.
    setShown(null);
    setRefused([]);
  };

  const preview = async () => {
    if (!held || !previewable) return;
    const setup = { ...held.setup, selection: ids.map((id) => ({ type: "resource" as const, id })) };
    const running = new AbortController();
    check.current = running;
    setPhase("checking");
    setShown(null);
    setRefused([]);
    try {
      const out = await previewWorkerSource({ org, namespace }, setup, { signal: running.signal });
      if (running.signal.aborted) return;
      const answered = shownOf(setup, out);
      if (answered) setShown(answered);
      else setRefused(refusalLines(out.status));
    } catch (e) {
      // A preview writes nothing; one that Cancel or a closed dialog stopped did not fail.
      if (!running.signal.aborted) setRefused([humanizeError(e, { read: true })]);
    } finally {
      if (!running.signal.aborted) {
        check.current = null;
        setPhase("idle");
      }
    }
  };

  const stop = () => {
    check.current?.abort();
    check.current = null;
    setPhase("idle");
  };

  const save = async () => {
    if (!shown || phase !== "idle") return;
    if (expired(shown.expiresAt)) {
      expire();
      return;
    }
    setPhase("saving");
    setRefused([]);
    try {
      const out = await registerWorkerSource({ org, namespace }, shown.setup, shown.fingerprint, shown.evidence);
      if (!mounted.current) return;
      if (out.status !== "ok") {
        // The server no longer honours the preview: it is not sent again.
        if (out.status === "stale") setShown(null);
        setRefused(refusalLines(out.status));
        return;
      }
      // The word's own sentence speaks of every copy; a replacement removes some.
      const said =
        out.copies === "retiring" && typeof out.retiring === "number"
          ? retiringWords(out.retiring)
          : copiesWords({ copies: out.copies ?? undefined });
      toast(`Saved ${out.name || name}.${said ? ` ${said}` : ""}`, "ok");
      onSaved();
      onOpenChange(false);
    } catch (e) {
      if (mounted.current) setRefused([humanizeError(e)]);
    } finally {
      if (mounted.current) setPhase("idle");
    }
  };

  const retry = () => {
    setRead({ kind: "loading" });
    setNonce((n) => n + 1);
  };

  return (
    <DialogFrame
      open={open}
      // A save in flight holds the dialog, so its answer is shown and the list is read again.
      onOpenChange={(v) => {
        if (phase !== "saving") onOpenChange(v);
      }}
      title={`Edit the selection of ${name}`}
      description="One resource id a line, in order. A preview shows what the change adds, removes and keeps before anything is saved."
      footer={
        <>
          {/* While a check runs, Cancel stops it and keeps what was typed. */}
          <Button
            type="secondary"
            htmlType="button"
            disabled={phase === "saving"}
            onClick={() => (phase === "checking" ? stop() : onOpenChange(false))}
          >
            Cancel
          </Button>
          <Button
            type="secondary"
            htmlType="button"
            loading={phase === "checking"}
            disabled={!previewable}
            onClick={() => void preview()}
          >
            Preview
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={phase === "saving"}
            disabled={!shown || phase !== "idle"}
            onClick={() => void save()}
          >
            Save
          </Button>
        </>
      }
    >
      {read.kind === "loading" && <Loading label="Loading the selection" />}
      {read.kind === "unreadable" && <p className="text-sm">{UNREADABLE}</p>}
      {read.kind === "failed" && <ErrorNote>{read.error}</ErrorNote>}
      {(read.kind === "unreadable" || read.kind === "failed") && (
        <Button type="secondary" htmlType="button" onClick={retry}>
          Retry
        </Button>
      )}
      {held && (
        <>
          <MetaList>
            <MetaRow label="Mode">{held.mode}</MetaRow>
            {held.copy && <MetaRow label="Copies">{held.copy}</MetaRow>}
          </MetaList>
          <WorkerResourceField
            org={org}
            namespace={namespace}
            account={{
              workerId: held.setup.worker_id,
              profileDigest: held.setup.profile_digest,
              connectionId: held.setup.connection_id,
            }}
            ids={ids}
            onChange={edit}
            disabled={phase !== "idle"}
            problem={problem}
            hint={unchanged ? "Nothing changed" : ""}
          />
          {phase === "checking" && <Loading layout="inline" label={CHECKING} />}
          {/* Mounted before it has text, so the preview is announced when it arrives. */}
          <div role="status" className="space-y-1 text-sm">
            {shown?.lines.map((line) => (
              <p key={line} className="m-0">
                {line}
              </p>
            ))}
          </div>
          {refused.length > 0 && (
            <ErrorNote>
              {refused.map((line) => (
                <span key={line} className="block">
                  {line}
                </span>
              ))}
            </ErrorNote>
          )}
        </>
      )}
    </DialogFrame>
  );
}
