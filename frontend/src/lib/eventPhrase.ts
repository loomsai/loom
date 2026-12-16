// The words of the event that makes a memory out of date, as the server's label prints them.
// Apart from lib/outOfDate.ts: the header search shows them and loads on every page, and
// outOfDate.ts brings the Tasks page's vocabulary with it.
import type { EventRef } from "../api";
import { parseChTime } from "./chTime";

/** The UTC day of a time, "2026-12-09": the day the server's phrases print. */
export function utcDate(time: Date): string {
  return time.toISOString().slice(0, 10);
}

/** What happened to the item, as the server's label prints it: "PR #4127 merged
 *  2026-12-09", "issue #4090 closed as not planned 2026-12-08", "branch feat/x merged in
 *  PR #41 2026-12-05". */
export function eventPhrase(event: EventRef): string {
  const at = parseChTime(event.at);
  const day = at ? ` ${utcDate(at)}` : "";
  if (event.kind === "branch") return `branch ${event.ref} merged${event.pr ? ` in PR #${event.pr}` : ""}${day}`;
  if (event.kind === "issue") {
    const how = event.state_reason === "not_planned" ? "closed as not planned" : "closed";
    return `issue ${event.ref} ${how}${day}`;
  }
  const how = event.state === "merged" ? "merged" : "closed without merging";
  return `PR ${event.ref} ${how}${day}`;
}
