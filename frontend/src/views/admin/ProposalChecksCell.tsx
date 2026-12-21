// The state of a proposal's suite checks as the Proposals list serves it on each row: the
// Suite checks column of the list, and the line a review shows to a role that cannot read
// the comparison. Every state and count is the server's.
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import type { MemoryProposal, SuiteChecks } from "../../api";
import { fmtInt } from "../../lib/format";

/** What `memory.proposals` notes in `degraded` when it could not read the checks. */
const UNREAD_NOTE = "memory.proposals: checks_unread";

/** Whether the list answer says the server could not read the checks of its rows. */
export const checksUnread = (degraded: string[] | undefined): boolean =>
  (degraded ?? []).some((note) => note.startsWith(UNREAD_NOTE));

/** Whether the list draws the column: a listed row has checks, or none could be read. A
 *  namespace with no suite keeps its columns. */
export const hasChecksColumn = (rows: MemoryProposal[], unread: boolean): boolean =>
  unread || rows.some((p) => p.checks != null);

/** `headers` with the Suite checks column before the last one, when the list draws it. */
export function withChecksHeader<H extends { label: unknown }>(headers: H[], shown: boolean) {
  if (!shown) return headers;
  return [...headers.slice(0, -1), { label: "Suite checks", width: "170px" }, ...headers.slice(-1)];
}

/** A state in a few words and the badge that carries them. A satisfied state is neutral,
 *  never a success: a pass says nothing about the questions the suite does not ask. A
 *  `missing` or `outdated` state with drifted cases says so first: only a publish that pins
 *  the current evidence clears them, and a run before it would be spent. */
export function checksWords(c: Pick<SuiteChecks, "state" | "passed" | "failed" | "unavailable" | "drifted">): {
  text: string;
  state: BadgeState;
} {
  if (c.state === "satisfied")
    return { text: `${fmtInt(c.passed)} of ${fmtInt(c.passed + c.failed + c.unavailable)} passed`, state: "neutral" };
  if (c.state === "failed") return { text: `${fmtInt(c.failed)} failed`, state: "danger" };
  const drifted = c.drifted ?? 0;
  if ((c.state === "missing" || c.state === "outdated") && drifted > 0)
    return { text: `${fmtInt(drifted)} drifted: pin current evidence`, state: "warning" };
  if (c.state === "outdated") return { text: "Results outdated", state: "warning" };
  if (c.state === "missing")
    return { text: c.unavailable > 0 ? `${fmtInt(c.unavailable)} could not run` : "No results yet", state: "warning" };
  // A state this build does not hold: the server's word for it.
  return { text: c.state, state: "neutral" };
}

/** The state of a text a required suite holds, in the same words; null when the server
 *  served no state (a token narrowed below the namespace). A state served without its
 *  counts shows as the server's word for it. */
export function heldWords(h: {
  state: string;
  passed?: number | null;
  failed?: number | null;
  unavailable?: number | null;
  drifted?: number | null;
}): { text: string; state: BadgeState } | null {
  if (!h.state) return null;
  const { passed, failed, unavailable } = h;
  if (typeof passed !== "number" || typeof failed !== "number" || typeof unavailable !== "number")
    return { text: h.state, state: "neutral" };
  return checksWords({ state: h.state, passed, failed, unavailable, drifted: h.drifted ?? 0 });
}

/** The Suite checks cell of one row: its state as one badge, nothing for a key no suite
 *  covers, and plain words when the server could not read the checks. */
export function ChecksCell({ checks, unread }: { checks: SuiteChecks | null | undefined; unread: boolean }) {
  if (!checks) return unread ? <span className="text-xs text-text-muted">Checks unavailable</span> : null;
  const { text, state } = checksWords(checks);
  // A required suite holds an accept until its checks are satisfied.
  const words = checks.required ? `${text} · required` : text;
  return <Badge text={words} state={state} size="sm" ellipsisContent={false} />;
}
