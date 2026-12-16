// The words of the Audit log's Events tab: its filters, its counts and its notices.

/** The periods the list reads, newest events first; the first is the default. The value is
 *  the number of days, as the address holds it. */
export const AUDIT_PERIODS: { value: string; label: string }[] = [
  { value: "7", label: "7 days" },
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
];
export type AuditPeriodDays = 7 | 30 | 90;

/** The label of a period, as a sentence names it ("the last 30 days"). */
export function periodLabel(days: AuditPeriodDays): string {
  return AUDIT_PERIODS.find((p) => p.value === String(days))?.label ?? AUDIT_PERIODS[0].label;
}

export const PERIOD_GROUP = "Time window";

export const ONLY_THIS_ACTOR = "Only this actor";
export const ONLY_THIS_EVENT_TYPE = "Only this event type";

export const actorChip = (actor: string) => `Actor: ${actor}`;
export const removeActorChip = (actor: string) => `Remove filter: actor ${actor}`;
/** `label` is the event type's plain label, never the type itself. */
export const eventChip = (label: string) => `Event: ${label}`;
export const removeEventChip = (label: string) => `Remove filter: event ${label}`;

/** The text box filters the rows the page holds and asks the server nothing. */
export const FILTER_PLACEHOLDER = "Filter the loaded events";

/** The toolbar's count while the text box holds text. */
export const matchCount = (shown: number, loaded: number) => `${shown} of ${loaded} loaded events match`;

/** Beside "Load more": how far the loaded rows reach. */
export const newestOf = (loaded: number, period: string) =>
  `Showing the newest ${loaded === 1 ? "1 event" : `${loaded} events`} of the last ${period}. Load more to look further back.`;

export const noEventsIn = (period: string) => `No audit events in the last ${period}.`;

export const ACTOR_FILTER_IGNORED =
  "This server is a release behind and ignored the actor filter. The list shows every actor.";

// The notice while the server counts audit rows it could not write. It says "may": the
// count names no organization and no namespace, so this list may not be the one missing a row.
export const LOG_MAY_BE_INCOMPLETE = "This log may be incomplete.";
export const EVENTS_NOT_WRITTEN = " Some audit events could not be written, so they may be missing from this list.";
/** Drawn only while the problem notice on the page lists that problem. */
export const SEE_PROBLEM_NOTICE = " The problem notice on this page says what to do.";

export const REQUEST = "Request";
export const COPY = "Copy";
export const COPY_REQUEST_ID = "Copy the request id";
export const NAMESPACE = "Namespace";
