// A skill's Fetches tab: what the request ledger holds of the skill over the window
// picked, in the server's own sentences, one row a revision that was fetched and, for an
// administrator of the namespace, who fetched it. A fetch is an answered read of the
// skill's text: the tab says "fetched", and nothing about what a session did with it.
import { lazy, Suspense, useId, useState } from "react";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import {
  SKILL_USAGE_DEFAULT_DAYS,
  SKILL_USAGE_WINDOWS,
  skillUsage,
  type SkillFetchSubject,
  type SkillUsageResponse,
} from "../../api";
import { ListTime, Loading, SectionHeading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { TIME_WINDOW, windowLabel } from "../../lib/skillWords";
import { useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

// Mounted beside the counts whatever their read's state, so a change of window does not
// read its runs again: the section reads no window, and only once it is unfolded.
const ServedRevisionsSection = lazy(() =>
  import("../../flows/ServedRevisions").then((m) => ({ default: m.ServedRevisionsSection })),
);

/** The page's read of one skill's usage: the answer, or the failure. */
export interface UsageRead {
  answer: SkillUsageResponse | null;
  error: unknown;
}

/** How a fetch reached the server, in the words the command prints. */
const OVER: Record<string, string> = {
  mcp: "over MCP",
  http: "over HTTP (the command, an SDK or a job)",
};

const WINDOWS = SKILL_USAGE_WINDOWS.map((days) => ({ value: String(days), label: windowLabel(days) }));

/** `usage` is the page's read of the skill's usage over `days`, null while it is in
 *  flight. `onDays` gets the window pressed. The window's control stays in view while the
 *  read is in flight and when it failed, so the option pressed keeps the focus; the counts
 *  of one window are never drawn under another. */
export function FetchesTab({
  namespace,
  name,
  usage,
  days,
  onDays,
  onRetry,
}: {
  namespace: string;
  name: string;
  usage: UsageRead | null;
  days: number;
  onDays: (days: number) => void;
  onRetry: () => void;
}) {
  if (usage !== null && usage.answer === null && isOpAbsent(usage.error))
    return <p className="m-0 text-sm text-text-muted">Fetch counts are not available on this deployment yet.</p>;
  const answer = usage?.answer ?? null;
  const skill = (answer?.skills ?? []).find((s) => s.name === name) ?? null;
  const fetches = skill?.fetches ?? [];
  return (
    <div className="space-y-3 text-sm">
      <ButtonGroup
        aria-label={TIME_WINDOW}
        options={WINDOWS}
        selected={String(days)}
        onClick={(value) => onDays(SKILL_USAGE_WINDOWS.find((w) => String(w) === value) ?? SKILL_USAGE_DEFAULT_DAYS)}
      />
      {usage === null && <Loading label="Loading fetches" />}
      {usage !== null && answer === null && (
        <ListState kind="error" things="fetches" error={usage.error} onRetry={onRetry} />
      )}
      {skill && <p className="m-0 wrap-anywhere">{skill.statement}</p>}
      {fetches.length > 0 && (
        <div className="rounded-lg border border-border overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">Fetches of each revision</caption>
            <thead>
              <tr>
                <th scope="col">Revision</th>
                <th scope="col">Sessions</th>
                <th scope="col">Principals</th>
                <th scope="col">Last fetched</th>
                <th scope="col">Looks</th>
              </tr>
            </thead>
            <tbody>
              {fetches.map((f) => (
                <tr key={f.revision}>
                  <th scope="row" className="font-normal">
                    {f.revision}
                  </th>
                  <td>at least {f.sessions.toLocaleString()}</td>
                  <td>at least {f.subjects.toLocaleString()}</td>
                  <td>{f.last_at ? <ListTime time={f.last_at} quiet /> : "—"}</td>
                  <td>{f.inspector_fetches.toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {fetches.length > 0 && (
        <p className="m-0 text-xs text-text-muted">
          A look is a read from this dashboard, the assistant or a command that shows a skill. It is shown here and is
          not counted as a fetch.
        </p>
      )}
      {answer && <p className="m-0 text-xs text-text-muted wrap-anywhere">{answer.statement}</p>}
      {skill && <WhoFetched namespace={namespace} name={name} days={days} />}
      {/* The runs that read each revision and their grades, from the read record. */}
      <Suspense fallback={null}>
        <ServedRevisionsSection key={`${namespace}/${name}`} namespace={namespace} kind="skill" itemKey={name} />
      </Suspense>
    </div>
  );
}

/** One read of who fetched the skill, or its failure, with what was asked. */
interface SubjectsRead {
  key: string;
  subjects: SkillFetchSubject[];
  error: unknown;
}

/** Who fetched each revision over `days`. The request is an administrator's: nobody else's
 *  page makes it, and the server refuses it to anyone else. */
function WhoFetched({ namespace, name, days }: { namespace: string; name: string; days: number }) {
  const identity = useIdentity();
  const heading = useId();
  // `by_subject` takes the role a decision takes: admin on the namespace.
  const administers = useOpReason("skill.decide", namespace) === null;
  const [reads, setReads] = useState(0);
  const [read, setRead] = useState<SubjectsRead | null>(null);
  const key = `${identity.org}/${namespace}/${name}/${days}/${reads}`;
  useAbortableEffect(
    async (signal, live) => {
      if (!administers) return;
      try {
        const answer = await skillUsage({ org: identity.org, namespace }, { name, days, bySubject: true, signal });
        const subjects = (answer.skills ?? []).find((s) => s.name === name)?.subjects ?? [];
        if (live()) setRead({ key, subjects, error: null });
      } catch (e) {
        if (live()) setRead({ key, subjects: [], error: e });
      }
    },
    [administers, identity.org, namespace, name, days, reads],
  );
  if (!administers) return null;
  const now = read?.key === key ? read : null;
  return (
    <section aria-labelledby={heading}>
      <SectionHeading id={heading} level={3} label="Who fetched" />
      {now === null && <Loading label="Loading who fetched" />}
      {now !== null && now.error !== null && (
        <ListState kind="error" things="who fetched" error={now.error} onRetry={() => setReads((n) => n + 1)} />
      )}
      {now !== null && now.error === null && now.subjects.length === 0 && (
        <p className="m-0 text-text-muted">The ledger holds no read of a published revision in this window.</p>
      )}
      {now !== null && now.subjects.length > 0 && (
        <ul aria-label="Who fetched" className="m-0 list-none space-y-1 p-0">
          {now.subjects.map((s) => (
            <li
              key={`${s.subject}:${s.revision}:${s.transport}:${s.consumer}`}
              className="flex flex-wrap items-baseline gap-x-1 wrap-anywhere"
            >
              <span className="font-mono">{s.subject || "no sign-in"}</span>
              <span>fetched revision {s.revision} between</span>
              <ListTime time={s.first_at} quiet />
              <span>and</span>
              <ListTime time={s.last_at} quiet />
              <span>
                , {OVER[s.transport] ?? `over ${s.transport}`}, as <span className="font-mono">{s.consumer}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
