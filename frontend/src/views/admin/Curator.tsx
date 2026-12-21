import { useId, useState, type MouseEvent, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { ProgressBar } from "@clickhouse/click-ui/ProgressBar";
import { Table } from "@clickhouse/click-ui/Table";
import { getMemoryById, isPassRun, listRunsPage, PASS_AGENT } from "../../api";
import {
  CURATOR_FINDINGS_MAX,
  curatorStatus,
  type CuratorBudget,
  type CuratorCorrectionLink,
  type CuratorDrafts,
  type CuratorFinding,
  type CuratorFindings,
  type CuratorLastPass,
  type CuratorPrimer,
  type CuratorProposals,
  type CuratorReports,
  type CuratorStatus,
  type CuratorStewardship,
} from "../../api/curator";
import { UnmetSetup, unmetSetup } from "../../components/CuratorSetup";
import { ListTime, Loading, Panel, SectionHeading, Stat } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import {
  cutSentence,
  needNewOpinion,
  OVER_SCAN_CAP,
  QUESTIONS,
  questionLine,
  showOther,
  took,
} from "../../lib/curatorWords";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, listTimeTitle, relativeTime, utcDay } from "../../lib/format";
import { parseChTime } from "../../lib/chTime";
import { isModifiedClick } from "../../lib/graphLink";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { navigationHref, useIdentity, useStore } from "../../lib/state";
import { stateLabel } from "../../lib/stewardship";
import { isTaskStatus, STATUS_META } from "../../lib/tasks";
import { useOpReason } from "../../lib/useOpReason";
import { openButtonRows, useRowNav } from "../../lib/useRowNav";
import { useShowMore } from "../../lib/useShowMore";
import { useFindingsDraftStart, usePinnedDraftStart, type DraftStart } from "../skills/StartDraft";

/** Why a section lists nothing, by the server's code. */
const UNAVAILABLE: Record<string, string> = {
  too_large: "Too many rows to list here",
  no_usage_labels: "No usage labels in this namespace yet",
};
/** A code this build has no words for still says the section is not listed. */
const reasonOf = (code: string) => UNAVAILABLE[code] ?? "Not available";
/** The startup budget lists no row: its `too_large` names what was not measured. */
const primerReasonOf = (code: string) => (code === "too_large" ? "Too many pinned facts to measure" : reasonOf(code));

/** Why the "Out of date" card shows no fact for its cited document, by the server's code. */
const CITING_UNAVAILABLE: Record<string, string> = {
  too_large:
    "More facts cite a document than this list reads, so facts whose cited document changed or was deleted are not shown.",
  unavailable:
    "The cited documents could not be read, so facts whose cited document changed or was deleted are not shown.",
};
/** A code this build has no words for still says those facts are not shown. */
const citingReasonOf = (code: string) =>
  CITING_UNAVAILABLE[code] ?? "Facts whose cited document changed or was deleted are not shown.";
/** What lists a fact for its cited document, and what takes it off the list. */
const CITING_RULE =
  "A fact that cites a document is listed when the document's title or text changes or the document is deleted. Saving the fact's text takes it off the list.";

/** Under the "Out of date" table: why the facts that cite a document are not shown, when
 *  they are not, then the rule that lists such a fact. */
function CitingNote({ code }: { code: string }) {
  return (
    <div className="mt-2 space-y-1">
      {code && <Line>{citingReasonOf(code)}</Line>}
      <p className="text-xs text-text-muted">{CITING_RULE}</p>
    </div>
  );
}

/** The findings a card draws before its control draws the rest. The tab asks each section
 *  for the most the report lists (`CURATOR_FINDINGS_MAX`). */
const FIRST_SHOWN = 10;

/** A finding's row: a fact can be listed under more than one reason. */
const rowId = (f: CuratorFinding) => `${f.memory_id}/${f.code}`;
/** How a folded list tells its findings apart and finds the key each row opens with. */
const ROWS = { key: rowId, rows: openButtonRows };

/** The finding whose key did not open its fact, and why. */
interface Unopened {
  finding: CuratorFinding;
  text: string;
}

/** The line for a fact the read by id did not answer in this namespace. */
const UNOPENED =
  "This fact can't be opened from here. It may have been deleted; if not, open it by its key in Memories.";

const HEADERS = [{ label: "Fact" }, { label: "Why it is listed" }, { label: "Count", width: "90px" }];

const days = (n: number) => (n === 0 ? "Under a day" : n === 1 ? "1 day" : `${fmtInt(n)} days`);

/** The days a pin candidate's days and readers are counted over: the server's window. */
const PIN_WINDOW_DAYS = 7;

/** What a pin candidate was served on and to: its days of the window, then its readers and
 *  their sessions. Days alone when the answer counts no readers for it, as one from a
 *  server that sends none does; no sessions when no read named one. */
function servedLine(f: CuratorFinding): string {
  const said = `Served on ${fmtInt(f.count)} of ${PIN_WINDOW_DAYS} days`;
  if (typeof f.readers !== "number") return said;
  const readers = `${fmtInt(f.readers)} ${f.readers === 1 ? "reader" : "readers"}`;
  if (!f.sessions) return `${said} to ${readers}`;
  return `${said} to ${readers} in ${fmtInt(f.sessions)} ${f.sessions === 1 ? "session" : "sessions"}`;
}

/** One section of the report: a titled card, named by its heading. */
function Card({ title, actions, children }: { title: string; actions?: ReactNode; children: ReactNode }) {
  const id = useId();
  return (
    <Panel as="section" aria-labelledby={id}>
      <SectionHeading label={title} level={2} id={id} actions={actions} />
      {children}
    </Panel>
  );
}

const Line = ({ children }: { children: ReactNode }) => <p className="m-0 text-sm text-text-muted">{children}</p>;

/** How a pass ended, by the server's code. A code this build has no words for is shown as
 *  it is. */
const OUTCOMES: Record<string, string> = {
  ok: "counted every section",
  time_bound: "reached its time limit and counted part of the sections",
  mode_changed: "stopped when the mode was turned off",
  erasure: "kept no count, because an erasure reached the namespace",
  error: "a read failed",
  abandoned: "it never finished",
};

/** What the tab says of a pass: when it started and how it ended. */
interface PassFacts {
  startedAt: string;
  status: string;
  outcome: string;
}

/** The newest pass in one line. */
function LastPass({ pass }: { pass: PassFacts }) {
  const how = OUTCOMES[pass.outcome] ?? pass.outcome;
  const ended =
    pass.status === "active"
      ? "still running"
      : pass.status === "failed"
        ? `failed: ${how || "no reason recorded"}`
        : how;
  return (
    <Line>
      Last pass <ListTime time={pass.startedAt} />
      {ended && `: ${ended}`}
    </Line>
  );
}

/** How the model work of a pass ended, by the server's code. A code this build has no
 *  words for is shown as it is. */
const MODEL: Record<string, string> = {
  ok: "the model answered",
  not_called: "no call was made",
  no_provider: "the deployment has no model provider",
  off: "the org's model calls are switched off, or the switch could not be read",
  over_cap: "the curator's share of the daily cost cap was spent",
  unavailable: "three calls in a row failed",
};

const usd = (amount: number) => `$${amount.toFixed(4)}`;

/** What the curator spent over the cap's window against its share of the namespace's daily cost cap. */
function spent(budget: CuratorBudget): string {
  if (budget.unavailable) return "The curator's spend could not be read.";
  const own = usd(budget.curator_spent_24h_usd);
  return budget.cap_usd > 0
    ? `The curator spent ${own} of its ${usd(budget.curator_cap_usd)} share of the daily cost cap over the current hour and the 24 before it.`
    : `The curator spent ${own} over the current hour and the 24 before it. This namespace has no daily cost cap.`;
}

/** The model work of a pass that ran in `assist` mode: how it ended, its calls and what
 *  they cost, then the curator's spend against its share. A pass in another mode calls no
 *  model and draws nothing. */
function ModelWork({ pass, budget }: { pass: CuratorLastPass; budget: CuratorBudget | null | undefined }) {
  if (pass.mode !== "assist" || !pass.model) return null;
  const calls = pass.llm_calls ?? 0;
  return (
    <Line>
      Model work of the last pass: {MODEL[pass.model] ?? pass.model}; {fmtInt(calls)} {calls === 1 ? "call" : "calls"},{" "}
      {usd(pass.spend_usd ?? 0)}. {budget && spent(budget)}
    </Line>
  );
}

/** What the correction step of a pass did with the namespace's reported facts: the
 *  server's words for each code and its count, in the order served. A pass that took up
 *  no reported fact, and a server that sends no such counts, draw nothing. */
function PassCorrections({ pass }: { pass: CuratorLastPass }) {
  const counted = pass.corrections ?? [];
  if (counted.length === 0) return null;
  return <Line>Corrections: {counted.map((c) => `${c.title || c.code} (${fmtInt(c.count)})`).join(", ")}.</Line>;
}

/** What a pass decided about the questions people keep asking and the open
 *  missing-knowledge reports: a named list, one line per code in the order served, each the
 *  server's words for the code and its count as sent. A pass that counted no question, and
 *  a server that sends no such counts, draw nothing. */
function PassQuestions({ pass }: { pass: CuratorLastPass }) {
  const label = useId();
  const counted = pass.questions ?? [];
  if (counted.length === 0) return null;
  return (
    <div>
      <p id={label} className="m-0 text-sm text-text-muted">
        {QUESTIONS}
      </p>
      <ul aria-labelledby={label} className="m-0 mt-1 list-none space-y-0.5 p-0 pl-3 text-sm text-text-muted">
        {counted.map((q) => (
          <li key={q.code}>{questionLine(q)}</li>
        ))}
      </ul>
    </div>
  );
}

/** When the state's pass is due: relative, with the UTC time beside it. A time that is not
 *  ahead reads "now", since the worker's next tick takes the pass; `late` says how long ago
 *  it was due, which only the overdue state does. */
function due(time: string | null | undefined, late: boolean): string {
  const at = parseChTime(time);
  if (!at) return "soon";
  // Within a second ahead is the two clocks' skew, as `relativeTime` reads it.
  if (!late && at.getTime() - Date.now() <= 1000) return "now";
  return `${relativeTime(time)} (${listTimeTitle(time)})`;
}

/** What each state says, and the badge that leads it. A state this build has no words for
 *  draws the last pass and the link alone. */
const STATES: Record<
  string,
  { badge: string; tone: "neutral" | "success" | "info" | "warning" | "danger"; say: (dueAt: string) => string }
> = {
  off: {
    badge: "Off",
    tone: "neutral",
    say: () =>
      "No scheduled pass reads this namespace. With the mode Findings only, a pass counts what this tab lists and records that it ran; it calls no model. The findings below are computed each time the tab opens, in either mode.",
  },
  deployment_off: {
    badge: "Not running",
    tone: "neutral",
    say: () =>
      "An operator has not turned the curator on for this deployment, so no scheduled pass runs. The findings below are computed each time the tab opens.",
  },
  waiting: { badge: "On", tone: "info", say: (at) => `The first pass is due ${at}.` },
  overdue: {
    badge: "Overdue",
    tone: "warning",
    say: (at) => `A pass was due ${at}. The worker is behind or stopped.`,
  },
  failed: { badge: "Failed", tone: "danger", say: (at) => `The last pass failed. The next is due ${at}.` },
  ok: { badge: "On", tone: "success", say: (at) => `The next pass is due ${at}.` },
};

/** Whether the scheduled pass runs in the namespace, what the namespace's mode still needs
 *  with who can change each, its newest pass with how long it took, its model work, what it
 *  decided about its questions and its corrections, and the way to the passes on the Runs
 *  page. A pass that is still running, and a row that holds no duration, say no duration.
 *  A server that sends no state draws nothing. */
function ScheduledPass({ status }: { status: CuratorStatus }) {
  const navigate = useStore((s) => s.navigate);
  if (!status.state) return null;
  const words = STATES[status.state];
  const last = status.last_pass;
  return (
    <Card
      title="Scheduled pass"
      actions={
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => navigate("runs", { query: { agent: PASS_AGENT } })}
        >
          Pass history
        </Link>
      }
    >
      <div className="space-y-2">
        {words && (
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <Badge text={words.badge} state={words.tone} size="sm" />
            <p className="m-0 min-w-0 flex-1 text-sm">
              {words.say(due(status.next_due_at, status.state === "overdue"))}
            </p>
          </div>
        )}
        <UnmetSetup entries={unmetSetup(status.setup, status.mode)} />
        {last && <LastPass pass={{ startedAt: last.started_at, status: last.status, outcome: last.outcome }} />}
        {last && last.duration_ms > 0 && <Line>{took(last.duration_ms)}</Line>}
        {last && <ModelWork pass={last} budget={status.budget} />}
        {last && <PassQuestions pass={last} />}
        {last && <PassCorrections pass={last} />}
      </div>
    </Card>
  );
}

/** The days the decided proposals and drafts are counted over, and the decisions against
 *  the model's opinion: the server's window. */
const DECISION_WINDOW_DAYS = 30;

/** What the Proposals card says of the decisions people made against the model's opinion:
 *  how many, and since when if the stored opinions reach back less than the window before
 *  `now`; why they were not counted; "" for a namespace with no stored opinion. */
function overriddenLine(proposals: CuratorProposals, now: number): string {
  if (proposals.overridden_unavailable)
    return proposals.overridden_unavailable === "too_large"
      ? "Decisions against the model's opinion are not counted: there are too many to read."
      : "Decisions against the model's opinion are not available.";
  const against = proposals.overridden_30d ?? 0;
  if (!proposals.overridden_since && against <= 0) return "";
  const said = `People decided against the model's opinion ${fmtInt(against)} ${against === 1 ? "time" : "times"}`;
  const since = parseChTime(proposals.overridden_since);
  if (!since || since.getTime() <= now - DECISION_WINDOW_DAYS * 86_400_000) return `${said}.`;
  return `${said} since ${utcDay(proposals.overridden_since ?? "")}, as far back as the stored opinions reach.`;
}

/** Under the queue's figures: what was accepted and rejected over 7 and 30 days, then the
 *  decisions against the model's opinion. Nothing for a server that sends no such counts. */
function DecidedLine({ proposals }: { proposals: CuratorProposals }) {
  if (typeof proposals.accepted_30d !== "number") return null;
  const against = overriddenLine(proposals, Date.now());
  return (
    <Line>
      Last 7 days: {fmtInt(proposals.accepted_7d)} accepted, {fmtInt(proposals.rejected_7d)} rejected. Last{" "}
      {DECISION_WINDOW_DAYS} days: {fmtInt(proposals.accepted_30d)} accepted, {fmtInt(proposals.rejected_30d)} rejected.
      {against && ` ${against}`}
    </Line>
  );
}

/** The proposal queue in counts, with the way to the tab that decides them. Under the
 *  counts: when more are pending than that tab lists at once, and how many hold an opinion
 *  that is no longer served. A server that sends neither fact draws neither line. */
function ProposalsCard({ proposals }: { proposals: CuratorProposals }) {
  const navigate = useStore((s) => s.navigate);
  const withheld = needNewOpinion(proposals.opinion_withheld);
  return (
    <Card
      title="Proposals"
      actions={
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => navigate("admin:review_queue", { query: { tab: "proposals" } })}
        >
          Open Proposals
        </Link>
      }
    >
      {proposals.unavailable ? (
        <Line>{reasonOf(proposals.unavailable)}</Line>
      ) : (
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Stat label="Pending" value={fmtInt(proposals.pending)} />
            <Stat label="Oldest waiting" value={proposals.pending > 0 ? days(proposals.oldest_days) : "—"} />
            <Stat label="Filed in 7 days" value={fmtInt(proposals.filed_7d)} />
            <Stat label="Decided in 7 days" value={fmtInt(proposals.decided_7d)} />
          </div>
          <DecidedLine proposals={proposals} />
          {proposals.over_scan_cap === true && <Line>{OVER_SCAN_CAP}</Line>}
          {withheld && <Line>{withheld}</Line>}
        </div>
      )}
    </Card>
  );
}

/** Under what the Drafted answers card shows: the drafts decided in the window. Nothing for
 *  a server that sends no such counts, and nothing beside drafts that could not be read
 *  unless a draft was decided: the counts of a failed read are zeros. */
function DraftsDecidedLine({ drafts }: { drafts: CuratorDrafts }) {
  if (typeof drafts.accepted_30d !== "number") return null;
  const [accepted, rejected, rewritten] = [drafts.accepted_30d, drafts.rejected_30d ?? 0, drafts.rewritten_30d ?? 0];
  if (drafts.unavailable && accepted + rejected + rewritten === 0) return null;
  return (
    <Line>
      Last {DECISION_WINDOW_DAYS} days: {fmtInt(accepted)} accepted, {fmtInt(rejected)} rejected, {fmtInt(rewritten)}{" "}
      rewritten.
    </Line>
  );
}

/** For a namespace in `assist` mode with a mirrored source: the server's note on which
 *  searches count there, and how many questions of the newest pass wait for searches
 *  recorded before that rule to expire. Null in another mode, without a mirrored source and
 *  from a server that sends no note. */
function mirroredSource(status: CuratorStatus): { note: string; waiting: number } | null {
  const note = status.mirrored_source_note;
  if (status.mode !== "assist" || !status.mirrored_source || !note) return null;
  const waiting = (status.last_pass?.questions ?? [])
    .filter((q) => q.code === "older_misses")
    .reduce((n, q) => n + q.count, 0);
  return { note, waiting };
}

/** The curator's drafted answers that wait for review, against the most that may, each
 *  with the way to its review in the Learnings tab. `mirrored` adds its two lines at the
 *  foot. */
function DraftedAnswersCard({
  drafts,
  mirrored,
}: {
  drafts: CuratorDrafts;
  mirrored: ReturnType<typeof mirroredSource>;
}) {
  const navigate = useStore((s) => s.navigate);
  return (
    <Card title="Drafted answers">
      <div className="space-y-2">
        {drafts.unavailable ? (
          <Line>The drafted answers could not be read just now.</Line>
        ) : drafts.open === 0 && drafts.items.length === 0 ? (
          <Line>No drafts waiting</Line>
        ) : (
          <div className="space-y-2">
            <Line>
              {fmtInt(drafts.open)} of {fmtInt(drafts.cap)} waiting for review. The curator drafts no further answer
              while {fmtInt(drafts.cap)} wait.
            </Line>
            <ul className="m-0 list-none space-y-1 p-0">
              {drafts.items.map((draft) => (
                <li key={draft.candidate_id} className="min-w-0">
                  <Link
                    component="button"
                    type="button"
                    size="sm"
                    weight="mono"
                    className="min-w-0 max-w-full break-all text-left"
                    aria-label={`Review the draft ${draft.memory_key}`}
                    onClick={() =>
                      navigate("admin:review_queue", { query: { tab: "learnings", candidate: draft.candidate_id } })
                    }
                  >
                    {draft.memory_key}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        )}
        <DraftsDecidedLine drafts={drafts} />
        {mirrored && <Line>{mirrored.note}</Line>}
        {mirrored && mirrored.waiting > 0 && (
          <Line>
            Waiting for {fmtInt(mirrored.waiting)} {mirrored.waiting === 1 ? "question" : "questions"} recorded before
            this rule to expire.
          </Line>
        )}
      </div>
    </Card>
  );
}

/** Why the stewardship counts are missing, by the server's code. */
const COUNTS_UNAVAILABLE: Record<string, string> = {
  too_large: "Counts are not available: the namespace holds more items under stewardship than one read counts.",
};
/** The section's code for a failed read, which fills no field: neither a count nor the inbox. */
const UNREADABLE = "unreadable";

/** The items under stewardship by state, as the server counted them, where the weekly
 *  reminder goes and the newest one posted, with the way to the tab that lists the items.
 *  A state with no item draws no figure. */
function StewardshipCard({ section }: { section: CuratorStewardship }) {
  const navigate = useStore((s) => s.navigate);
  const counts = Object.entries(section.by_state ?? {}).filter(([, n]) => n > 0);
  const nobody = section.nobody_to_act ?? 0;
  const inbox = section.reminder_inbox ?? "";
  const last = section.last_reminder;
  return (
    <Card
      title="Stewardship"
      actions={
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => navigate("admin:review_queue", { query: { tab: "stewardship" } })}
        >
          Open Stewardship
        </Link>
      }
    >
      {section.unavailable === UNREADABLE ? (
        <Line>The stewardship counts and the reminder could not be read just now.</Line>
      ) : (
        <div className="space-y-2">
          {section.unavailable ? (
            <Line>{COUNTS_UNAVAILABLE[section.unavailable] ?? "Counts are not available."}</Line>
          ) : counts.length === 0 && nobody === 0 ? (
            <Line>Nothing under stewardship needs attention.</Line>
          ) : (
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
              {counts.map(([state, n]) => (
                <Stat key={state} label={stateLabel(state)} value={fmtInt(n)} />
              ))}
              {nobody > 0 && <Stat label="Nobody to act" value={fmtInt(nobody)} />}
            </div>
          )}
          <Line>
            {inbox === ""
              ? "Reminders: off"
              : section.inbox_ok === false
                ? `Reminders are not posted: the inbox ${inbox} does not belong to the namespace.`
                : `Reminders: inbox ${inbox}`}
          </Line>
          {last && (
            <Line>
              Last reminder: week {last.week},{" "}
              {isTaskStatus(last.status) ? STATUS_META[last.status].label : last.status},{" "}
              <ListTime time={last.created_at} />.
              {/* The Tasks page opens a task of the namespace's own inboxes only. */}
              {section.inbox_ok !== false && (
                <>
                  {" "}
                  <Link
                    component="button"
                    type="button"
                    size="sm"
                    onClick={() => navigate("tasks", { query: { inbox, task: last.task_id } })}
                  >
                    Open the task
                  </Link>
                </>
              )}
            </Line>
          )}
        </div>
      )}
    </Card>
  );
}

/** What is spent of one startup budget. */
function Meter({ label, text, used, budget }: { label: string; text: string; used: number; budget: number }) {
  const pct = budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) : 0;
  return (
    <div>
      <div className="mb-1 flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
        <span>{label}</span>
        <span className="tabular-nums text-text-muted">{text}</span>
      </div>
      {/* Click UI's ProgressBar sets no role or value, so the meter's ARIA is passed in.
          Past the budget the bar stays full and the text says by how much. */}
      <ProgressBar
        type="small"
        progress={pct}
        role="meter"
        aria-label={label}
        aria-valuenow={pct}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuetext={text}
      />
    </div>
  );
}

/** The guide and the pinned facts, each against the startup budget it spends. Its action
 *  starts a skill draft from the pinned facts: a pinned rule is read by every session, the
 *  same rule in a skill only by a session whose task fits. */
function PrimerCard({ primer }: { primer: CuratorPrimer }) {
  const tokens = (used: number, budget: number) => `${fmtInt(used)} of ${fmtInt(budget)} tokens`;
  const facts = `${fmtInt(primer.pinned)} ${primer.pinned === 1 ? "fact" : "facts"}`;
  const draft = usePinnedDraftStart(useIdentity(), primer.unavailable ? null : primer.pinned);
  return (
    <Card title="Startup budget" actions={draft.control}>
      {draft.notice}
      <div className="space-y-3">
        {primer.over && <Badge text="Over budget" state="warning" size="sm" />}
        <Meter
          label="Guide"
          text={tokens(primer.guide_tokens, primer.guide_budget_tokens)}
          used={primer.guide_tokens}
          budget={primer.guide_budget_tokens}
        />
        {primer.unavailable ? (
          <div className="text-sm">
            <div className="mb-1">Pinned facts</div>
            <Line>{primerReasonOf(primer.unavailable)}</Line>
          </div>
        ) : (
          <Meter
            label="Pinned facts"
            text={`${facts}, ${tokens(primer.pinned_tokens, primer.pinned_budget_tokens)}`}
            used={primer.pinned_tokens}
            budget={primer.pinned_budget_tokens}
          />
        )}
      </div>
    </Card>
  );
}

/** What a count of open reports links to in the Reports tab: the report when there is one
 *  and its id is known, else the tab filtered to the reported item's key. */
const reportsQuery = (count: number, ref: string | undefined, key: string): Record<string, string> =>
  count === 1 && ref ? { tab: "reports", report: ref } : { tab: "reports", key };

const openReportsOn = (count: number, key: string) =>
  count === 1 ? `1 open report on ${key}` : `${fmtInt(count)} open reports on ${key}`;

/** A link into a tab of the Review queue: a modified click opens the address in a new
 *  tab, a plain one moves there. */
function QueueLink({ query, label, children }: { query: Record<string, string>; label?: string; children: ReactNode }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <Link
      href={navigationHref("admin:review_queue", query)}
      size="sm"
      aria-label={label}
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate("admin:review_queue", { query });
      }}
    >
      {children}
    </Link>
  );
}

/** The open reports on a fact or a document, as the link to them. */
function ReportCount({ count, reportId, itemKey }: { count: number; reportId: string | undefined; itemKey: string }) {
  return (
    <QueueLink query={reportsQuery(count, reportId, itemKey)} label={openReportsOn(count, itemKey)}>
      <span className="tabular-nums">{fmtInt(count)}</span>
    </QueueLink>
  );
}

const DOCUMENT_HEADERS = [{ label: "Document" }, { label: "Count", width: "90px" }];

/** The namespace's documents with an open incorrect or outdated report: each address opens
 *  the document, and its count links to its reports. */
function ReportedDocuments({ reports }: { reports: CuratorReports }) {
  const openDocument = useStore((s) => s.openDocument);
  if (reports.documents.length === 0) return null;
  return (
    <div className="mt-3">
      <Table
        aria-label="Reported documents"
        size="sm"
        headers={DOCUMENT_HEADERS}
        rows={reports.documents.map((d) => ({
          id: d.source_uri,
          items: [
            {
              label: (
                <Link
                  component="button"
                  type="button"
                  data-row-open=""
                  size="sm"
                  weight="mono"
                  className="min-w-0 max-w-full break-all text-left"
                  onClick={() => openDocument(d.source_uri)}
                >
                  {d.source_uri}
                </Link>
              ),
              overflowMode: "wrap",
            },
            { label: <ReportCount count={d.count} reportId={d.ref} itemKey={d.source_uri} /> },
          ],
        }))}
      />
      {/* The answer carries no total: a table as long as the most the report lists may be cut. */}
      {reports.documents.length >= CURATOR_FINDINGS_MAX && (
        <p className="mt-2 text-xs text-text-muted">The first {fmtInt(CURATOR_FINDINGS_MAX)} documents are listed.</p>
      )}
    </div>
  );
}

const openCount = (reports: CuratorReports) =>
  reports.missing + reports.incorrect + reports.outdated + (reports.remove ?? 0);

/** Whether the answer's reports leave the card nothing to say: they were read, none is
 *  open and nothing is unlisted. An answer with no reports says nothing either. */
const noReports = (reports: CuratorReports | null | undefined) =>
  !reports ||
  (!reports.unavailable && openCount(reports) === 0 && reports.documents.length === 0 && reports.not_listed <= 0);

/** The namespace's open reports in one line, with the way to the Reports tab: the counts by
 *  kind and the oldest report's age, and how many reported items are not listed. Reports
 *  that were not read show no number: a zero would read as no open report. */
function ReportsLine({ reports }: { reports: CuratorReports }) {
  const tab = <QueueLink query={{ tab: "reports" }}>Open the Reports tab</QueueLink>;
  const code = reports.unavailable;
  if (code && code !== "too_large")
    return (
      <Line>
        {code === "unreadable" ? "The open reports could not be read." : "The open reports are not available."} {tab}
      </Line>
    );
  if (!code && openCount(reports) === 0) return null;
  return (
    <Line>
      {code && "Too many reported items to list here. "}
      Open reports: {fmtInt(reports.incorrect)} incorrect, {fmtInt(reports.outdated)} outdated,{" "}
      {fmtInt(reports.missing)} missing knowledge
      {reports.remove ? `, ${fmtInt(reports.remove)} removal request${reports.remove === 1 ? "" : "s"}` : ""}.{" "}
      {parseChTime(reports.oldest_at) && (
        <>
          The oldest was filed <ListTime time={reports.oldest_at} />.{" "}
        </>
      )}
      {tab}
      {!code &&
        reports.not_listed > 0 &&
        (reports.not_listed === 1
          ? " 1 reported item is not listed here."
          : ` ${fmtInt(reports.not_listed)} reported items are not listed here.`)}
    </Line>
  );
}

/** What a reported fact's row says of the newest correction on its report, and whether the
 *  row links to it: the first rule that matches, by the plan's state, then the
 *  correction's state, then how it ended. `assist` is whether a pass prepares corrections
 *  in the namespace: where none does, the two sentences that promise the next pass end
 *  before that clause. */
function correctionWords(link: CuratorCorrectionLink, assist: boolean): { words: string; linked: boolean } {
  const linked = (words: string) => ({ words, linked: true });
  switch (link.plan_state) {
    case "awaiting_review":
    case "partly_applied":
      return linked("Correction prepared");
    case "stale":
      return linked(assist ? "The source changed; the next pass prepares it again." : "The source changed.");
    case "rejected":
      return linked("A prepared correction was rejected.");
    case "applied":
      return linked("A correction was accepted; the report is still open.");
  }
  if (link.state === "open") return linked("A correction is being prepared.");
  switch (link.result) {
    case "evidence_unavailable":
      // The useful act is adding a document, so the row links nowhere.
      return {
        words: assist
          ? "No shared document covers this; add one and the next pass tries again."
          : "No shared document covers this; add one.",
        linked: false,
      };
    case "no_correction_needed":
      return linked(
        link.by_curator ? "The curator found nothing to correct." : "A correction pass found nothing to correct.",
      );
    case "budget_exhausted":
      return linked("The correction stopped at its spending limit.");
  }
  return linked("The last try did not finish.");
}

/** Under a reported fact's reason: where the newest correction on its report stands, and
 *  the way to it in the Review queue's Corrections tab. */
function CorrectionLine({ finding, assist }: { finding: CuratorFinding; assist: boolean }) {
  const link = finding.correction;
  if (!link) return null;
  const said = correctionWords(link, assist);
  return (
    <div className="text-xs text-text-muted">
      {said.words}{" "}
      {said.linked && (
        <QueueLink
          query={{ tab: "corrections", correction: link.correction_id }}
          label={`Open the correction on ${finding.memory_key}`}
        >
          Open the correction
        </QueueLink>
      )}
    </div>
  );
}

/** The table of one list of findings, folded: the first `FIRST_SHOWN` rows, then under it
 *  how many of the listed findings are drawn beside the control that draws the rest. One
 *  press draws every listed row and moves the focus to the first it added. A list as long
 *  as the most the report lists says it holds the first of them: the answer carries no
 *  total. */
function FindingRows({
  title,
  items,
  onOpen,
  onServed,
  unopened,
  corrections,
}: {
  title: string;
  items: CuratorFinding[];
  onOpen: (finding: CuratorFinding) => void;
  onServed?: (finding: CuratorFinding) => void;
  unopened: Unopened | null;
  corrections?: { assist: boolean; unread: boolean };
}) {
  const { shown, list, moreLabel, showMore } = useShowMore<CuratorFinding, HTMLDivElement>(items, FIRST_SHOWN, ROWS);
  const cut = cutSentence(shown.length, items.length, CURATOR_FINDINGS_MAX);
  return (
    <>
      <div ref={list}>
        <Table
          aria-label={title}
          size="sm"
          headers={HEADERS}
          rows={shown.map((f) => ({
            id: rowId(f),
            items: [
              {
                label: (
                  <div className="min-w-0">
                    <Link
                      component="button"
                      type="button"
                      data-row-open=""
                      data-key={rowId(f)}
                      size="sm"
                      weight="mono"
                      className="min-w-0 max-w-full truncate text-left"
                      onClick={() => onOpen(f)}
                    >
                      {f.memory_key}
                    </Link>
                    {onServed && (
                      <div>
                        <Link
                          component="button"
                          type="button"
                          size="sm"
                          aria-label={`Served revisions of ${f.memory_key}`}
                          onClick={() => onServed(f)}
                        >
                          Served revisions
                        </Link>
                      </div>
                    )}
                    {unopened?.finding === f && (
                      <div role="status" className="text-xs text-text-muted">
                        {unopened.text}
                      </div>
                    )}
                  </div>
                ),
                overflowMode: "wrap",
              },
              {
                label: (
                  <div className="min-w-0">
                    <div>{f.title}</div>
                    {corrections && <CorrectionLine finding={f} assist={corrections.assist} />}
                    {f.code === "served_often" && <div className="text-xs text-text-muted">{servedLine(f)}</div>}
                    {f.ref && <div className="break-all font-mono text-xs text-text-muted">{f.ref}</div>}
                  </div>
                ),
                overflowMode: "wrap",
              },
              {
                label:
                  f.code === "problem_reported" && f.count > 0 ? (
                    <ReportCount count={f.count} reportId={f.ref} itemKey={f.memory_key} />
                  ) : f.count > 0 ? (
                    <span className="tabular-nums">{fmtInt(f.count)}</span>
                  ) : (
                    <span className="text-text-muted">—</span>
                  ),
              },
            ],
          }))}
        />
      </div>
      {(cut || moreLabel) && (
        <div className="mt-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
          {cut && <p className="m-0 text-xs text-text-muted">{cut}</p>}
          {moreLabel && (
            <Link component="button" type="button" size="sm" onClick={showMore}>
              {showOther(items.length - shown.length)}
            </Link>
          )}
        </div>
      )}
    </>
  );
}

/** One list of findings: each fact's key, which opens it, why it is listed in the server's
 *  words, and what the reason counts. A pin candidate says under its reason the days it was
 *  served on and the readers and sessions it was served to, and a section that leaves
 *  findings out says which above its table. A key that did not open its fact says why under it.
 *  A reported fact's count links to its report, or to its reports when it has several.
 *  The table is folded (`FindingRows`): a card draws its first findings and a control draws the rest.
 *  `reports` is the namespace's open reports, which the "Needs a second look" card alone
 *  passes: its reported documents and its line are drawn under the findings, also when the
 *  section itself lists nothing. `onServed`, which that card alone passes too, puts
 *  "Served revisions" under each key: it opens the fact on the runs its revisions were served to.
 *  `corrections`, which that card alone passes as well, puts under a reported fact's reason
 *  where the newest correction on its report stands, with the way to it, and says under the
 *  table when the corrections could not be read.
 *  `note` is drawn under the list. `draft`, which the "Pins to remove" card alone passes, is
 *  the card's action and what that action says. A section the answer does not hold draws nothing. */
function FindingsCard({
  title,
  section,
  onOpen,
  onServed,
  unopened,
  note,
  reports,
  corrections,
  draft,
}: {
  title: string;
  section: CuratorFindings | null | undefined;
  onOpen: (finding: CuratorFinding) => void;
  onServed?: (finding: CuratorFinding) => void;
  unopened: Unopened | null;
  note?: ReactNode;
  reports?: CuratorReports | null;
  corrections?: { assist: boolean; unread: boolean };
  draft?: DraftStart;
}) {
  if (!section) return null;
  return (
    <Card title={title} actions={draft?.control}>
      {draft?.notice}
      {/* What a listed section leaves out, in the server's words. */}
      {section.partial && !section.unavailable && (
        <div className="mb-2">
          <Line>{section.partial.title}</Line>
        </div>
      )}
      {section.unavailable ? (
        <Line>{reasonOf(section.unavailable)}</Line>
      ) : section.items.length === 0 ? (
        // An open report is something to do, and reports that were not read may hold one.
        noReports(reports) && <Line>Nothing to do</Line>
      ) : (
        <FindingRows
          title={title}
          items={section.items}
          onOpen={onOpen}
          onServed={onServed}
          unopened={unopened}
          corrections={corrections}
        />
      )}
      {corrections?.unread && (
        <p className="mt-2 text-xs text-text-muted">
          The prepared corrections could not be read, so the rows show none.
        </p>
      )}
      {reports && <ReportedDocuments reports={reports} />}
      {reports && !noReports(reports) && (
        <div className="mt-2">
          <ReportsLine reports={reports} />
        </div>
      )}
      {note}
    </Card>
  );
}

/** The pins worth removing, with the start of a skill draft from every fact the answer
 *  lists, drawn or not. */
function PinsToRemoveCard(props: Omit<Parameters<typeof FindingsCard>[0], "title" | "draft">) {
  const draft = useFindingsDraftStart(useIdentity(), props.section);
  return <FindingsCard title="Pins to remove" draft={draft} {...props} />;
}

/**
 * Curator: what in the namespace needs a person, one card per section of the report: the
 * proposal queue in counts, the drafted answers that wait for review, each with the way to
 * its review, the items under stewardship in counts with the weekly reminder,
 * the facts that need a second look, the facts out of date, the startup budget, and the
 * facts to pin or unpin. A finding's key opens the fact in the
 * memory drawer, where it is edited, pinned or unpinned; the panel changes no memory. The
 * startup budget and the pins to remove each start a skill draft, which the skill editor saves.
 *
 * A key can be held by more than one agent, user or session, and the drawer reads and
 * writes one of them. So a finding opens by its id: the fact's holder is read first, and
 * the drawer opens on that holder's row.
 *
 * It reads once when it opens, for a role that reaches the report, and leads with whether
 * the scheduled pass runs in the namespace. Any other role sees the role the report needs,
 * under the newest pass the run list serves it: when it ran and how it ended. A deployment
 * that does not serve the report says so in one line.
 */
export function CuratorPanel() {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  const reason = useOpReason("curator.status", identity.namespace);
  // A pass's row is a run of the namespace, which a role below the report's can list.
  const listsRuns = useOpReason("run.list", identity.namespace) === null;
  const [newest, setNewest] = useState<PassFacts | null>(null);
  const [status, setStatus] = useState<CuratorStatus | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // The finding whose key was pressed last, in a new object at each press: its fact's
  // holder is read, also when the same key is pressed again.
  // `section` is the drawer section the fact opens on.
  const [asked, setAsked] = useState<{ finding: CuratorFinding; section?: "served" } | null>(null);
  const [unopened, setUnopened] = useState<Unopened | null>(null);
  // Every finding on the panel is one row list, so the keys are one tab stop (lib/useRowNav).
  // A reported document is a row of that list too. With no row drawn the arrow keys stay
  // the page's.
  const anyFinding =
    [status?.flagged, status?.stale, status?.pin, status?.unpin].some((s) => s?.items.length) ||
    !!status?.flagged?.reports?.documents.length;
  const nav = useRowNav({ enabled: !inspectedMemoryKey && anyFinding });

  useAbortableEffect(
    (signal, live) => {
      // What is held may be another role's answer, or a failed read's.
      setStatus(null);
      setError(null);
      setAsked(null);
      setUnopened(null);
      if (reason) return;
      curatorStatus({ org: identity.org, namespace: identity.namespace }, { limit: CURATOR_FINDINGS_MAX, signal })
        .then((r) => live() && setStatus(r))
        .catch((e: unknown) => live() && setError(e));
    },
    [identity.org, identity.namespace, reload, reason],
  );

  useAbortableEffect(
    (signal, live) => {
      setNewest(null);
      if (!reason || !listsRuns) return;
      listRunsPage(
        { org: identity.org, namespace: identity.namespace },
        { agent: PASS_AGENT, limit: 1, fields: ["run_id", "agent", "status", "started_at", "metadata"], signal },
      )
        .then((page) => {
          // A caller's run can carry the curator's name: only a pass's id makes a row one.
          const row = page.runs.find(isPassRun);
          if (!live() || !row) return;
          const outcome = row.metadata?.outcome;
          setNewest({
            startedAt: row.started_at,
            status: row.status,
            outcome: typeof outcome === "string" ? outcome : "",
          });
        })
        // The line is an extra under the role the report needs: a failed read leaves that alone.
        .catch(() => {});
    },
    [identity.org, identity.namespace, reason, listsRuns],
  );

  useAbortableEffect(
    (signal, live) => {
      if (!asked) return;
      const { finding, section } = asked;
      const say = (text: string) => live() && setUnopened({ finding, text });
      // The row is only named here, so a high-sensitivity value is not read.
      getMemoryById(identity.org, finding.memory_id, { signal, omit_high_value: true })
        .then((row) => {
          if (!live()) return;
          // A restored copy keeps the id. The read answers no row for a deleted fact and for
          // a live one whose copy the person also reads, and the copy's row when only the
          // copy holds it: the line names none of them as the cause.
          if (!row.found || row.namespace !== identity.namespace) say(UNOPENED);
          else {
            // The drawer unfolds the section named here and clears it.
            useStore.setState({ inspectedSection: section });
            inspect(row.memory_key, { agent: row.agent, userId: row.user_id, sessionId: row.session_id });
          }
        })
        .catch((e: unknown) => say(`Couldn't open this fact: ${errorLine(e, { read: true })}`));
    },
    [asked],
  );

  if (reason)
    return (
      <div className="space-y-2">
        {newest && <LastPass pass={newest} />}
        <Line>{reason}</Line>
      </div>
    );
  if (error)
    return isOpAbsent(error) ? (
      <Line>The curator's findings are not available on this deployment yet.</Line>
    ) : (
      <ListState kind="error" things="the curator's findings" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (status === null) return <Loading label="Loading the curator's findings" />;
  const open = (finding: CuratorFinding, section?: "served") => {
    setUnopened(null);
    setAsked({ finding, section });
  };
  const list = { onOpen: open, unopened };
  return (
    <div ref={nav} className="space-y-4">
      <ScheduledPass status={status} />
      {status.proposals && <ProposalsCard proposals={status.proposals} />}
      {status.drafts && <DraftedAnswersCard drafts={status.drafts} mirrored={mirroredSource(status)} />}
      {status.stewardship && <StewardshipCard section={status.stewardship} />}
      <FindingsCard
        title="Needs a second look"
        section={status.flagged}
        reports={status.flagged?.reports}
        corrections={{ assist: status.mode === "assist", unread: !!status.flagged?.corrections_unavailable }}
        onServed={(finding) => open(finding, "served")}
        {...list}
      />
      <FindingsCard
        title="Out of date"
        section={status.stale}
        note={<CitingNote code={status.stale?.citing_unavailable ?? ""} />}
        {...list}
      />
      {status.primer && <PrimerCard primer={status.primer} />}
      <FindingsCard title="Worth pinning" section={status.pin} {...list} />
      <PinsToRemoveCard section={status.unpin} {...list} />
    </div>
  );
}
