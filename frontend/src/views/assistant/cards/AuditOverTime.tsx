import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { SectionHeading, Unavailable } from "../../../components/ui";
import { ExternalLink } from "../../../components/ui/ExternalLink";
import { docsUrl } from "../../../lib/docsLinks";
import { fmtInt, utcDay } from "../../../lib/format";
import { useStore } from "../../../lib/state";
import { useCardLinked } from "./linked";
import type { OverTime, OverTimeRead, OverTimeRow } from "./overTime";
import { useCardSection } from "./section";
import { kindWords, worklistKindLabel } from "./WorklistBody";

/**
 * The audit card's "Over time" section: the finding counts the curator's scheduled pass
 * stored by day, one row per code that was above zero on a stored day, with its count on
 * the newest and the first stored day of the window. It draws only what the card holds
 * (`over_time`), so a card restored from History shows its table without a read. A day
 * with no stored count is a gap the "N of M days stored" line names, never a zero; a code
 * that did not run reads "not counted"; a read that failed is said, never drawn as an
 * empty table. The section reads only: a row opens the finding, the worklist or the
 * check's sentence.
 */

/** The worklist starter as a row runs it, and why it cannot run now. */
export interface WorklistStarter {
  open: () => void;
  blocked: string | null;
}

const SOURCE_WORDS: Record<string, string> = { audit: "audit", validate: "validation", worklist: "worklist" };

/** The days an incomplete line names before "and N more". */
const INCOMPLETE_NAMED = 3;

/** A stored code as a person reads it. `auditLabel` is the audit card's own label for its
 *  codes. */
function rowLabel(row: OverTimeRow, auditLabel: (code: string) => string): string {
  if (row.source === "audit") return auditLabel(row.code);
  if (row.source === "worklist") return worklistKindLabel(row.code);
  return kindWords(row.code);
}

function Day({ day }: { day: string }) {
  return (
    <time dateTime={day} className="tabular whitespace-nowrap">
      {utcDay(day)}
    </time>
  );
}

const count = (n: number | null) => (n === null ? "not counted" : fmtInt(n));

function changeText(change: number | null): string {
  if (change === null) return "—";
  if (change === 0) return "no change";
  return `${change > 0 ? "+" : "-"}${fmtInt(Math.abs(change))}`;
}

const MUTED = "text-xs text-text-muted leading-relaxed";

export function AuditOverTimeSection({
  result,
  findingCodes,
  auditLabel,
  onOpenFinding,
  worklist,
}: {
  result: OverTimeRead;
  /** The codes the audit above lists: a row of one of them opens it. */
  findingCodes: ReadonlySet<string>;
  auditLabel: (code: string) => string;
  onOpenFinding: (code: string) => void;
  worklist: WorklistStarter;
}) {
  const { prefix, level } = useCardSection();
  const model = result.over_time;
  const unread = result.over_time_unread;
  // A server that does not serve the stored counts, or a card stored without them.
  if (!model && !unread) return null;
  const id = `${prefix}-over-time`;
  return (
    <section aria-labelledby={id} className="space-y-1.5" data-testid="audit-over-time">
      <SectionHeading id={id} level={level} label="Over time" />
      {model ? (
        <Stored
          model={model}
          findingCodes={findingCodes}
          auditLabel={auditLabel}
          onOpenFinding={onOpenFinding}
          worklist={worklist}
        />
      ) : (
        <p className="text-sm text-text-muted">
          {unread === "narrowed"
            ? "Stored counts need a token for the whole namespace."
            : "The stored counts could not be read. Read again to retry."}
        </p>
      )}
    </section>
  );
}

/** How counts come to be stored, and where the mode is set: the namespace's Settings dialog
 *  on the Namespaces page, which has no address of its own. */
function TurnOn({ lead, className }: { lead?: string; className: string }) {
  const linked = useCardLinked();
  return (
    <p className={className}>
      {lead && `${lead} `}
      Daily counts are stored when the curator worker runs and this namespace's curator mode is on.
      {linked && (
        <>
          {" "}
          <Link component="button" type="button" size="sm" onClick={() => useStore.getState().navigate("browse")}>
            Namespaces
          </Link>{" "}
          Set the mode under this namespace's Settings there.
        </>
      )}
    </p>
  );
}

function Stored({
  model,
  findingCodes,
  auditLabel,
  onOpenFinding,
  worklist,
}: {
  model: OverTime;
  findingCodes: ReadonlySet<string>;
  auditLabel: (code: string) => string;
  onOpenFinding: (code: string) => void;
  worklist: WorklistStarter;
}) {
  if (model.stored === 0 || model.newestDay === null) {
    if (!model.scheduled) return <TurnOn className="text-sm text-text-muted" />;
    const days = Math.ceil(model.cadenceSeconds / 86_400);
    return (
      <p className="text-sm text-text-muted">The first count is stored within {days > 1 ? `${days} days` : "a day"}.</p>
    );
  }
  const several = model.stored > 1 && model.firstDay !== null;
  const more = model.incomplete.length - INCOMPLETE_NAMED;
  return (
    <>
      {model.rows.length === 0 ? (
        <p className="text-sm text-text-muted">
          No finding was above zero on the {model.stored} {model.stored === 1 ? "day" : "days"} stored.
        </p>
      ) : (
        <div className="overflow-x-auto -mx-1 px-1">
          <table className="native-table text-sm">
            <caption className="sr-only">Stored finding counts on the newest and the first stored day</caption>
            <thead>
              <tr>
                <th scope="col">Finding</th>
                <th scope="col" className="text-right">
                  Newest · <Day day={model.newestDay} />
                </th>
                <th scope="col" className="text-right">
                  First
                  {several && model.firstDay !== null && (
                    <>
                      {" · "}
                      <Day day={model.firstDay} />
                    </>
                  )}
                </th>
                <th scope="col" className="text-right">
                  Change
                </th>
                <th scope="col">Last rose</th>
              </tr>
            </thead>
            <tbody>
              {model.rows.map((row) => (
                <Row
                  key={row.key}
                  row={row}
                  label={rowLabel(row, auditLabel)}
                  several={several}
                  listed={row.source === "audit" && findingCodes.has(row.code)}
                  onOpenFinding={onOpenFinding}
                  worklist={worklist}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className={MUTED} data-testid="over-time-stored">
        {model.stored} of {model.windowDays} days stored
      </p>
      {model.incomplete.length > 0 && (
        <p className={MUTED} data-testid="over-time-incomplete">
          Incomplete on{" "}
          {model.incomplete.slice(0, INCOMPLETE_NAMED).map((day, i) => (
            <span key={day}>
              {i > 0 && ", "}
              <Day day={day} />
            </span>
          ))}
          {more > 0 && ` and ${more} more`}: a report did not finish that day.
        </p>
      )}
      {model.notShown.length > 0 && (
        <p className={MUTED} data-testid="over-time-not-shown">
          Not shown to your role: {model.notShown.map(worklistKindLabel).join(", ")}.
        </p>
      )}
      <p className={MUTED}>The weekly reminder speaks for critical audit findings and validation errors.</p>
      {!model.scheduled && <TurnOn lead="Counts are not being stored now." className={MUTED} />}
    </>
  );
}

function Row({
  row,
  label,
  several,
  listed,
  onOpenFinding,
  worklist,
}: {
  row: OverTimeRow;
  label: string;
  /** More than one day is stored: the first day is another than the newest. */
  several: boolean;
  /** The audit above lists this row's code. */
  listed: boolean;
  onOpenFinding: (code: string) => void;
  worklist: WorklistStarter;
}) {
  const linked = useCardLinked();
  const [open, setOpen] = useState(false);
  // Unique in the conversation, which may hold two audit cards.
  const sentenceId = `${useCardSection().prefix}-over-time-check-${row.code}`;
  const check = linked && row.source === "validate";
  let name = <span className="font-medium text-text">{label}</span>;
  if (linked && listed)
    name = (
      <Button
        type="empty"
        htmlType="button"
        onClick={() => onOpenFinding(row.code)}
        aria-label={`Show ${label} in the findings`}
      >
        {label}
      </Button>
    );
  else if (linked && row.source === "worklist")
    name = (
      <Unavailable reason={worklist.blocked}>
        <Button type="empty" htmlType="button" onClick={worklist.open} aria-label={`Open the worklist: ${label}`}>
          {label}
        </Button>
      </Unavailable>
    );
  else if (check)
    name = (
      <Button
        type="empty"
        htmlType="button"
        aria-expanded={open}
        aria-controls={sentenceId}
        onClick={() => setOpen((v) => !v)}
      >
        {label}
      </Button>
    );
  return (
    <tr className="border-t border-border align-top" data-testid="over-time-row" data-key={row.key}>
      <td className="min-w-0">
        <div className="flex flex-wrap items-center gap-x-2">
          {name}
          <span className="text-xs text-text-muted">{SOURCE_WORDS[row.source] ?? row.source}</span>
        </div>
        {row.ruleChanged !== null && (
          <p className={MUTED}>
            Rule changed on <Day day={row.ruleChanged} />; earlier counts are not comparable.
          </p>
        )}
        {check && open && (
          // A div: the link draws its icon in one.
          <div id={sentenceId} className={MUTED} data-testid="over-time-check">
            {row.meaning && `${row.meaning} `}
            <ExternalLink href={docsUrl("features/namespaces-and-sharing.md", "reading-a-namespaces-health")} size="sm">
              About the checks
            </ExternalLink>
          </div>
        )}
      </td>
      <td className="text-right tabular">{count(row.newest)}</td>
      {/* A count before a rule change is not compared; with one day stored there is no other. */}
      <td className="text-right tabular">{row.ruleChanged !== null || !several ? "—" : count(row.first)}</td>
      <td className="text-right tabular">{changeText(row.change)}</td>
      <td>{row.lastRose === null ? "—" : <Day day={row.lastRose} />}</td>
    </tr>
  );
}
