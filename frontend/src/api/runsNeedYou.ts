// The Runs rail badge's one read of the run plane. Apart from `api/runs.ts`: the badge loads
// at boot, and importing the board's client would put all of it in the boot chunk.
import { post } from "../api";
import type { ActiveRun, RunActiveResponse, RunStateName } from "./runs";

// The states the badge asks for; `needsYou` then leaves out a turn that only ended.
const ASKED: readonly RunStateName[] = ["waiting_on_person", "stuck"];
/** The most runs one read lists (`limit`'s le): the badge counts every run that needs its
 *  person. */
export const RUN_ACTIVE_MAX_LIMIT = 500;

/** Whether a run needs its person: it is stuck, or it waits on them for anything but the
 *  reply to a turn that ended, which the board lists and the badge never counts. */
export function needsYou(r: Pick<ActiveRun, "state" | "reason">): boolean {
  return r.state === "stuck" || (r.state === "waiting_on_person" && r.reason !== "turn_ended");
}

export function runsBadgeLabel(n: number): string {
  return n === 1 ? "1 run needs you" : `${n} runs need you`;
}

/** How many of the viewer's own runs in `namespaces` need them; null when the server did not
 *  filter by person or state (a release behind), so a count would be wrong. */
export async function runsNeedingYou(org: string, namespaces: string[], signal?: AbortSignal): Promise<number | null> {
  const out = await post<Partial<RunActiveResponse>>(
    "/v1/run.active",
    { org, namespace: namespaces[0], namespaces, mine: true, states: ASKED, limit: RUN_ACTIVE_MAX_LIMIT },
    signal,
  );
  const ignored = out.ignored_args ?? [];
  if (ignored.includes("mine") || ignored.includes("states")) return null;
  return (out.runs ?? []).filter(needsYou).length;
}
