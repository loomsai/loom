/**
 * Library › Checks: the document check of the namespace shown, from one knowledge.inspect
 * read when the panel opens. Three sections: links and anchors, the repositories' flag
 * precision, and the content checks. Each finding lists its places, each opening its
 * document, and Load more pages it with its cursor. A rule the report did not run says why
 * and is never shown as clean.
 */
import { Fragment, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import {
  inspectChecks,
  inspectFinding,
  type DocumentCheckCode,
  type DocumentFinding,
  type FindingSection,
} from "../api";
import { LeaveOutOfChecks } from "../components/LeaveOutOfChecks";
import { Skeleton } from "../components/Skeleton";
import { LoadingSkeleton, SectionHeading } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { checkLabel, checkOutcomes, type CheckOutcome } from "../lib/documentChecks";
import { docsText } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { notApplied, notSupportedLine } from "../lib/notApplied";

// The places each finding lists before Load more.
const SAMPLE_LIMIT = 20;

export const CHECK_SECTIONS: ReadonlyArray<{
  label: "ui.checks.section.links" | "ui.checks.section.repositories" | "ui.checks.section.content";
  codes: readonly DocumentCheckCode[];
}> = [
  {
    label: "ui.checks.section.links",
    codes: ["anchor_broken", "anchor_invalid", "document_link_broken", "derived_from_gone"],
  },
  { label: "ui.checks.section.repositories", codes: ["anchor_precision_low"] },
  {
    label: "ui.checks.section.content",
    codes: ["near_duplicate_sections", "document_over_budget", "section_over_budget"],
  },
];

const CONTENT_CODES: ReadonlySet<DocumentCheckCode> = new Set(CHECK_SECTIONS[2].codes);

type State = { kind: "loading" } | { kind: "error"; message: string } | { kind: "ready"; outcomes: CheckOutcome[] };

export function LibraryChecks({
  org,
  namespace,
  onOpenDocument,
  writeReason,
}: {
  org: string;
  namespace: string;
  /** Open a place's document in the Library's preview. */
  onOpenDocument: (sourceUri: string) => void;
  /** Why the caller cannot write here, or null: "Leave out of content checks" says it. */
  writeReason: string | null;
}) {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [leftOut, setLeftOut] = useState<ReadonlySet<string>>(new Set());

  useAbortableEffect(
    async (signal, live) => {
      setState({ kind: "loading" });
      setLeftOut(new Set());
      try {
        const report = await inspectChecks({ org, namespace, sample_limit: SAMPLE_LIMIT }, signal);
        if (live()) setState({ kind: "ready", outcomes: checkOutcomes(report) });
      } catch (e) {
        if (live()) setState({ kind: "error", message: humanizeError(e, { read: true }) });
      }
    },
    [org, namespace],
  );

  const leaveOut: LeaveOut = {
    org,
    namespace,
    reason: writeReason,
    left: leftOut,
    onLeft: (sourceUri) => setLeftOut((s) => new Set(s).add(sourceUri)),
  };

  return (
    <section aria-labelledby="library-checks-title" className="mb-4 space-y-4 rounded-lg border border-border p-3">
      <SectionHeading id="library-checks-title" level={2} label={docsText("ui.checks.title")} />
      {state.kind === "loading" && (
        <LoadingSkeleton label="Running the document checks">
          <div className="space-y-2">
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        </LoadingSkeleton>
      )}
      {state.kind === "error" && (
        <p className="text-sm text-text-muted" role="status">
          {docsText("ui.checks.error", { message: state.message })}
        </p>
      )}
      {state.kind === "ready" && isClean(state.outcomes) && (
        <p className="text-sm text-text-muted">{docsText("ui.checks.empty", { namespace })}</p>
      )}
      {state.kind === "ready" &&
        !isClean(state.outcomes) &&
        CHECK_SECTIONS.map((s) => (
          <CheckSection
            key={s.label}
            label={docsText(s.label)}
            outcomes={state.outcomes.filter((o) => s.codes.includes(o.code))}
            org={org}
            namespace={namespace}
            onOpenDocument={onOpenDocument}
            leaveOut={leaveOut}
          />
        ))}
    </section>
  );
}

/** Every rule ran and found nothing, with nothing it left unchecked or listed. */
function isClean(outcomes: readonly CheckOutcome[]): boolean {
  return !outcomes.some(hasNews);
}

/** A rule that did not run, counted something, listed a place (shared boilerplate counts
 *  0 and is still shown) or left something unchecked. */
function hasNews(o: CheckOutcome): boolean {
  return !o.finding || o.finding.count > 0 || (o.finding.sections ?? []).length > 0 || o.notes.length > 0;
}

/** What a content finding's places need to leave their documents out. */
interface LeaveOut {
  org: string;
  namespace: string;
  reason: string | null;
  /** The documents left out since the panel opened. */
  left: ReadonlySet<string>;
  onLeft: (sourceUri: string) => void;
}

function CheckSection({
  label,
  outcomes,
  org,
  namespace,
  onOpenDocument,
  leaveOut,
}: {
  label: string;
  outcomes: CheckOutcome[];
  org: string;
  namespace: string;
  onOpenDocument: (sourceUri: string) => void;
  leaveOut: LeaveOut;
}) {
  const shown = outcomes.filter(hasNews);
  const clean = outcomes.filter((o) => !shown.includes(o));
  return (
    <section aria-label={label} className="space-y-2 text-sm">
      <h3 className="section-label">{label}</h3>
      {shown.length > 0 && (
        <ul className="space-y-2">
          {shown.map((o) =>
            o.finding ? (
              <FindingBlock
                key={o.code}
                code={o.code}
                finding={o.finding}
                notes={o.notes}
                org={org}
                namespace={namespace}
                onOpenDocument={onOpenDocument}
                leaveOut={CONTENT_CODES.has(o.code) ? leaveOut : null}
              />
            ) : (
              <li key={o.code} className="pane-card" data-code={o.code}>
                <span className="font-semibold text-text">{checkLabel(o.code)}</span>
                <p className="text-xs text-text-muted">{docsText("ui.checks.not_checked", { reason: o.reason })}</p>
              </li>
            ),
          )}
        </ul>
      )}
      {clean.length > 0 && (
        <p className="text-xs text-text-muted">
          {docsText("ui.checks.clean")}: {clean.map((o) => checkLabel(o.code)).join(", ")}
        </p>
      )}
    </section>
  );
}

function FindingBlock({
  code,
  finding: f,
  notes,
  org,
  namespace,
  onOpenDocument,
  leaveOut,
}: {
  code: DocumentCheckCode;
  finding: DocumentFinding;
  notes: string[];
  org: string;
  namespace: string;
  onOpenDocument: (sourceUri: string) => void;
  /** The content checks' "Leave out of content checks"; null on the other findings. */
  leaveOut: LeaveOut | null;
}) {
  const mounted = useMounted();
  const [places, setPlaces] = useState<FindingSection[]>(f.sections ?? []);
  const [cursor, setCursor] = useState(f.next_sample_cursor ?? null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const head = `library-check-${code}`;

  const more = async () => {
    if (!cursor) return;
    setBusy(true);
    setProblem("");
    try {
      const page = await inspectFinding({ org, namespace, finding: code, sample_cursor: cursor });
      if (!mounted.current) return;
      const ignored = notApplied(page, ["finding", "sample_cursor"]);
      if (ignored.length > 0) {
        setProblem(notSupportedLine(ignored[0]));
        setCursor(null);
        return;
      }
      const next = page.findings.find((x) => x.code === code);
      setPlaces((p) => [...p, ...(next?.sections ?? [])]);
      setCursor(next?.next_sample_cursor ?? null);
    } catch (e) {
      if (mounted.current) setProblem(docsText("ui.checks.more_error", { message: humanizeError(e, { read: true }) }));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <li className="pane-card space-y-1.5" aria-labelledby={head} data-code={code}>
      <div className="flex flex-wrap items-center gap-2">
        <h4 id={head} className="font-semibold text-text">
          {checkLabel(code)}
        </h4>
        <span className="tabular text-text">{docsText("ui.checks.found", { n: fmtInt(f.count) })}</span>
        {f.severity === "warning" && <Badge text="Warning" state="warning" size="sm" />}
        <span className="font-mono text-xs text-text-muted">{code}</span>
      </div>
      <p className="text-xs text-text-muted">{f.detail}</p>
      {notes.map((n) => (
        <p key={n} className="text-xs text-text-muted">
          {n}
        </p>
      ))}
      <Places places={places} label={checkLabel(code)} onOpenDocument={onOpenDocument} leaveOut={leaveOut} />
      {(f.repositories ?? []).length > 0 && (
        <ul className="space-y-1" aria-label={`Repositories of ${checkLabel(code)}`}>
          {(f.repositories ?? []).map((r) => (
            <li key={`${r.repo}-${r.dimension}-${r.value}`} className="text-xs">
              <span className="tabular">
                {docsText("ui.checks.low", {
                  repo: r.repo,
                  value: r.value,
                  share: `${Math.round(r.precision * 100)}%`,
                  closed: fmtInt(r.closed),
                })}
              </span>
              <span className="text-text-muted"> · {r.remedy}</span>
            </li>
          ))}
        </ul>
      )}
      {cursor && (
        <BusyButton busy={busy} type="secondary" htmlType="button" onClick={() => void more()}>
          {docsText("ui.dialog.load_more")}
        </BusyButton>
      )}
      {problem && (
        <p className="text-xs text-text-muted" role="status">
          {problem}
        </p>
      )}
      <p className="text-xs text-text">{docsText("ui.checks.what_to_do", { remedy: f.remedy })}</p>
    </li>
  );
}

/** A finding's places in the server's order; near-duplicate groups as lists of their own,
 *  a boilerplate group dimmed and said not to count. */
function Places({
  places,
  label,
  onOpenDocument,
  leaveOut,
}: {
  places: FindingSection[];
  label: string;
  onOpenDocument: (sourceUri: string) => void;
  leaveOut: LeaveOut | null;
}) {
  if (places.length === 0) return null;
  const groups = groupsOf(places);
  return (
    <ul className="space-y-1" aria-label={`Places of ${label}`}>
      {groups.map((g, k) =>
        g.group ? (
          <li
            key={k}
            className={g.boilerplate ? "opacity-60" : undefined}
            data-boilerplate={g.boilerplate || undefined}
          >
            <p className="text-xs text-text-muted">
              {g.boilerplate ? docsText("ui.checks.boilerplate") : docsText("ui.checks.group", { n: String(g.group) })}
            </p>
            <ul className="ml-3 space-y-0.5">
              {g.places.map((p, j) => (
                <Place key={j} place={p} onOpenDocument={onOpenDocument} leaveOut={g.boilerplate ? null : leaveOut} />
              ))}
            </ul>
          </li>
        ) : (
          <Fragment key={k}>
            {g.places.map((p, j) => (
              <Place key={j} place={p} onOpenDocument={onOpenDocument} leaveOut={leaveOut} />
            ))}
          </Fragment>
        ),
      )}
    </ul>
  );
}

interface PlaceGroup {
  group: number;
  boilerplate: boolean;
  places: FindingSection[];
}

/** Consecutive places of one group together; places of no group (0) as one run. */
export function groupsOf(places: readonly FindingSection[]): PlaceGroup[] {
  const out: PlaceGroup[] = [];
  for (const p of places) {
    const group = p.group ?? 0;
    const last = out[out.length - 1];
    if (last && last.group === group) last.places.push(p);
    else out.push({ group, boilerplate: !!p.boilerplate, places: [p] });
  }
  return out;
}

function Place({
  place: p,
  onOpenDocument,
  leaveOut,
}: {
  place: FindingSection;
  onOpenDocument: (sourceUri: string) => void;
  leaveOut: LeaveOut | null;
}) {
  return (
    <li className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      <Link component="button" type="button" size="sm" onClick={() => onOpenDocument(p.source_uri)}>
        <span className="font-mono break-all">{p.source_uri}</span>
        {p.section && <> › {p.section}</>}
        {p.line > 0 && <span className="tabular">:{p.line}</span>}
      </Link>
      {p.detail && <span className="text-text-muted">{p.detail}</span>}
      {leaveOut && (
        <LeaveOutOfChecks
          org={leaveOut.org}
          namespace={leaveOut.namespace}
          sourceUri={p.source_uri}
          reason={leaveOut.reason}
          left={leaveOut.left.has(p.source_uri)}
          onLeft={leaveOut.onLeft}
        />
      )}
    </li>
  );
}
