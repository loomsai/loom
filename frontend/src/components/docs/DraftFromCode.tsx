import { useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import {
  type CodeDraftDoc,
  type CodeDraftTargets,
  type DraftDocRow,
  type DraftTarget,
  codeDraftDoc,
  codeDraftTargets,
} from "../../api/codeDrafts";
import { needsMaintainer } from "../../lib/callReason";
import { DOCS_TEXT, type DocsTextKey, docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { utcDate } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent, isOpAbsentNotMissing } from "../../lib/opAbsent";
import { focusViewHeading } from "../../lib/place";
import { navigationHref, useStore } from "../../lib/state";
import { confirmAction } from "../ConfirmDialog";
import { toast } from "../Toast";
import { BusyButton } from "../ui/BusyButton";
import { Loading } from "../ui/Loading";
import { Unavailable } from "../ui/Unavailable";

type Targets =
  | { status: "loading" }
  | { status: "absent" }
  | { status: "failed"; line: string }
  | { status: "done"; answer: CodeDraftTargets };

type Answered = { status: "outcome"; row: DraftDocRow; degraded: string[] };

/** What a click on one target's button did; a target with no entry is idle. `over` is the
 *  outcome a call was started from: it stays shown while the call runs, so the button pressed
 *  in it keeps the focus. */
type Act =
  | { status: "busy"; over?: Answered }
  | Answered
  | { status: "stopped" }
  | { status: "limit"; line: string }
  | { status: "refused"; line: string };

/** An act with something to show in place of its target's button. */
type Shown = Exclude<Act, { status: "busy" }>;

type Flags = { again?: true; replace_edits?: true };

/** A scope's path as the buttons and lines name it. */
function named(path: string): string {
  return path || docsText("ui.covering.root");
}

/** The words of each `degraded` code a one-path draft answers; another code is not one. */
function degradedLines(codes: string[]): string[] {
  return codes
    .map((code) => `ui.covering.degraded.${code}`)
    .filter((key): key is DocsTextKey => key in DOCS_TEXT)
    .map((key) => docsText(key));
}

function openInLibrary(namespace: string, doc: string, draft = "") {
  useStore.getState().navigate("knowledge", { query: draft ? { doc, draft } : { doc }, namespace });
}

/** An outcome's text in place of its target's button, which takes the focus when it shows and
 *  again when the answer to one of its buttons replaces it. */
function Outcome({ act, children }: { act: Shown; children: ReactNode }) {
  const at = useRef<HTMLDivElement>(null);
  useEffect(() => at.current?.focus(), [act]);
  return (
    <div ref={at} tabIndex={-1} className="flex flex-col gap-1">
      {children}
    </div>
  );
}

/**
 * Explore's Draft a document, under an empty Docs covering panel of a file: a button
 * for the file's directory and one for its module above it, with their file counts, that
 * draft into the repository's trunk and open the draft's review in the Library. A target
 * whose draft waits shows Review instead; a reader sees the buttons disabled with what they
 * need and the command that drafts into a namespace they write. Any other outcome replaces
 * its button and takes the focus. An older server, or a repository the caller cannot read,
 * shows nothing. `repo` is any of the repository's code namespaces.
 */
export function DraftFromCode({ org, repo, path }: { org: string; repo: string; path: string }) {
  const whoami = useStore((s) => s.whoami);
  const [targets, setTargets] = useState<Targets>({ status: "loading" });
  const [retry, setRetry] = useState(0);
  const [acts, setActs] = useState<Record<string, Act>>({});
  const [status, setStatus] = useState("");
  const retried = useRef(false);
  const first = useRef<HTMLButtonElement>(null);
  const busy = useRef(false);
  // Draft calls end with the component: the server goes on, and the next load shows the draft.
  const life = useRef<AbortController | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    life.current = ctl;
    return () => ctl.abort();
  }, []);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await codeDraftTargets(org, repo, path, signal);
        if (live()) setTargets({ status: "done", answer });
      } catch (err) {
        if (!live()) return;
        // An older server, or a repository the covering read above already reported.
        setTargets(isOpAbsent(err) ? { status: "absent" } : { status: "failed", line: errorLine(err, { read: true }) });
      }
    },
    [org, repo, path, retry],
  );

  const shownNothing = targets.status === "absent" || (targets.status === "done" && !targets.answer.targets.length);
  useEffect(() => {
    if (!retried.current || targets.status === "failed" || targets.status === "loading") return;
    retried.current = false;
    if (shownNothing) focusViewHeading();
    else first.current?.focus();
  }, [targets, shownNothing]);

  async function draft(answer: CodeDraftTargets, target: DraftTarget, flags: Flags = {}) {
    const signal = life.current?.signal;
    if (busy.current || !signal) return;
    busy.current = true;
    setActs((a) => {
      const was = a[target.path];
      return { ...a, [target.path]: { status: "busy", over: was?.status === "outcome" ? was : undefined } };
    });
    setStatus(docsText("ui.covering.drafting", { path: named(target.path) }));
    let act: Act | null;
    try {
      act = outcomeOf(await codeDraftDoc(org, { repo: answer.repo, path: target.path || ".", ...flags }, signal));
    } catch (err) {
      act = signal.aborted ? null : refusal(err, target);
    } finally {
      busy.current = false;
    }
    if (signal.aborted) return; // unmounted: nothing to show
    setStatus("");
    setActs((a) => {
      const { [target.path]: _, ...rest } = a;
      return act ? { ...rest, [target.path]: act } : rest;
    });
  }

  /** The act a draft answer shows; null when it opened the draft's review. */
  function outcomeOf(out: CodeDraftDoc): Act | null {
    const row = out.documents[0];
    if (!row) return out.stopped ? { status: "stopped" } : null;
    if (row.outcome !== "draft") return { status: "outcome", row, degraded: out.degraded };
    // The page changes: a line under the button would never be read.
    for (const line of degradedLines(out.degraded)) toast(line, "info");
    openInLibrary(out.namespace, row.source_uri, row.draft_id);
    return null;
  }

  if (targets.status === "loading") return <Loading layout="inline" label={docsText("ui.covering.targets_loading")} />;
  if (targets.status === "absent") return null;
  if (targets.status === "failed")
    return (
      <div role="alert" className="flex flex-wrap items-center gap-2">
        <span>{docsText("ui.covering.targets_failed", { error: targets.line })}</span>
        <Button
          type="secondary"
          htmlType="button"
          onClick={() => {
            retried.current = true;
            setRetry((n) => n + 1);
          }}
        >
          {docsText("ui.covering.retry")}
        </Button>
      </div>
    );
  const { answer } = targets;
  if (!answer.targets.length) return null;
  const needs = answer.may_draft ? null : needsMaintainer(answer.repo, whoami);
  const anyBusy = Object.values(acts).some((a) => a.status === "busy");
  const draftsLink = (
    <Link href={navigationHref("admin:review_queue", { tab: "document_drafts" }, answer.namespace)} size="sm">
      {docsText("ui.covering.document_drafts")}
    </Link>
  );

  function body(target: DraftTarget, index: number): ReactNode {
    const act = acts[target.path];
    const at = { path: named(target.path) };
    const ref = index === 0 ? first : undefined;
    const shown = act?.status === "busy" ? act.over : act;
    if (shown) return <Outcome act={shown}>{outcome(target, shown, at, act?.status === "busy")}</Outcome>;
    if (!act && target.state === "waiting")
      return (
        <div className="flex flex-wrap items-center gap-2">
          <span>{docsText("ui.covering.draft_waiting", at)}</span>
          <Button
            ref={ref}
            type="secondary"
            htmlType="button"
            onClick={() => openInLibrary(answer.namespace, target.source_uri, target.draft_id)}
          >
            {docsText("ui.covering.review")}
          </Button>
        </div>
      );
    const label = docsText(target.kind === "module" ? "ui.covering.draft_module" : "ui.covering.draft_dir", {
      ...at,
      files: docsCount("ui.covering.files", target.files),
    });
    return (
      <div>
        <Unavailable reason={needs}>
          <BusyButton
            ref={ref}
            type="secondary"
            htmlType="button"
            busy={act?.status === "busy"}
            aria-disabled={anyBusy || undefined}
            onClick={() => void draft(answer, target)}
          >
            {label}
          </BusyButton>
        </Unavailable>
      </div>
    );
  }

  function outcome(target: DraftTarget, act: Shown, at: { path: string }, busyHere: boolean): ReactNode {
    if (act.status === "stopped")
      return (
        <p>
          {docsText("ui.covering.draft_stopped")} {draftsLink}
        </p>
      );
    if (act.status === "limit")
      return (
        <p>
          {act.line} {draftsLink}
        </p>
      );
    if (act.status === "refused") return <p>{act.line}</p>;
    const { row } = act;
    const open = (
      <Button type="secondary" htmlType="button" onClick={() => openInLibrary(answer.namespace, row.source_uri)}>
        {docsText("ui.covering.open_document")}
      </Button>
    );
    // The outcome's own draft button: the call it starts keeps it on the page, busy.
    const again = (label: DocsTextKey, onClick: () => void) => (
      <BusyButton
        type="secondary"
        htmlType="button"
        busy={busyHere}
        aria-disabled={anyBusy || undefined}
        onClick={onClick}
      >
        {docsText(label)}
      </BusyButton>
    );
    let line: string;
    let actions: ReactNode;
    if (row.outcome === "skipped") {
      const r = row.rejected;
      const who = { ...at, by: r?.by ?? "", date: utcDate(r?.at), note: r?.note ?? "" };
      line = docsText(r?.note ? "ui.covering.draft_skipped" : "ui.covering.draft_skipped_no_note", who);
      actions = again("ui.covering.draft_anyway", () => void draft(answer, target, { again: true }));
    } else if (row.outcome === "edited_since_draft") {
      line = docsText("ui.covering.draft_edited", at);
      actions = (
        <>
          {open}
          {again("ui.covering.redraft_anyway", async () => {
            if (busy.current) return; // one call at a time: never confirm a redraft that would be dropped
            const yes = await confirmAction({
              title: docsText("ui.covering.redraft_confirm_title"),
              message: docsText("ui.covering.redraft_confirm_body"),
              confirmLabel: docsText("ui.covering.redraft_anyway"),
              danger: true,
            });
            if (yes) void draft(answer, target, { replace_edits: true });
          })}
        </>
      );
    } else if (row.draft_id) {
      line = docsText("ui.covering.draft_waiting", at);
      actions = (
        <Button
          type="secondary"
          htmlType="button"
          onClick={() => openInLibrary(answer.namespace, row.source_uri, row.draft_id)}
        >
          {docsText("ui.covering.review")}
        </Button>
      );
    } else {
      line = docsText("ui.covering.draft_unchanged", at);
      actions = open;
    }
    return (
      <>
        <p>{line}</p>
        {degradedLines(act.degraded).map((l) => (
          <p key={l}>{l}</p>
        ))}
        <div className="flex flex-wrap items-center gap-2">{actions}</div>
      </>
    );
  }

  return (
    <div className="flex flex-col gap-2">
      {answer.targets.map((t, i) => (
        <div key={t.path}>{body(t, i)}</div>
      ))}
      {needs && (
        <p className="wrap-anywhere">
          {docsText("ui.covering.draft_needs", { needs, command: answer.targets[0].command })}
        </p>
      )}
      <p role="status" aria-live="polite">
        {status}
      </p>
    </div>
  );
}

/** The act a failed draft call shows. A timeout is the bound this page set: the server may
 *  still finish, so it never reads as a cancel. */
function refusal(err: unknown, target: DraftTarget): Act {
  // A DOMException is not an Error in every engine: the name is read off the object.
  if (typeof err === "object" && err !== null && "name" in err && err.name === "TimeoutError")
    return { status: "refused", line: docsText("ui.covering.draft_timeout", { path: named(target.path) }) };
  if (err instanceof ApiError && err.code === "DRAFT_LIMIT") return { status: "limit", line: errorLine(err) };
  if (isOpAbsentNotMissing(err)) return { status: "refused", line: docsText("ui.covering.draft_not_supported") };
  return { status: "refused", line: errorLine(err) };
}
