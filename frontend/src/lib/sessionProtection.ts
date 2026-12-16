// The dashboard's session protection: the header every request declares it with, and the
// mark that keeps the promise behind it. The promise is that text of a private source
// reaches nothing the dashboard sends later on its own. The server flags an answer that
// holds such text with a top-level `mirrored: true`; the first one marks this browser
// profile, and a marked browser sends nothing unasked. The dashboard has one sender that
// acts without a person, the `ui.vitals` post (lib/vitals.ts): any later automatic sender
// of session content checks `marked()` before it sends.
//
// The mark is one localStorage key, so it covers every tab, a reload and a saved chat
// opened later. Nothing in the dashboard removes it (not a sign-out, another person's
// sign-in or deleting the saved chats): it names no person, and text one person saw may
// still be on a page or in a saved chat. Clearing the site's data removes it.
import { isRecord } from "./guards";

/** The declaration, sent on every request to an operation. */
export const DECLARATION: Readonly<Record<string, string>> = { "X-Loom-Session-Protection": "v1" };

const KEY_MARKED = "loom_session_protection_marked_v1";

// This tab's own copy of the mark, which holds when storage refuses the write.
let seen = false;

/** Mark this browser: it has shown text of a private source. */
export function mark(): void {
  seen = true;
  try {
    localStorage.setItem(KEY_MARKED, "1");
  } catch {
    /* refused: the tab's flag still holds */
  }
}

/** Whether this browser is marked. Storage that cannot be read counts as marked. */
export function marked(): boolean {
  if (seen) return true;
  try {
    return localStorage.getItem(KEY_MARKED) !== null;
  } catch {
    return true;
  }
}

/** Read the server's flag off one parsed answer, refusal or stream event. Only the top
 *  level is read: the server sets the flag there, and a deeper walk would take a
 *  document's own field of that name for it. A flag that is present and not a Boolean is
 *  damaged and reads as set. */
export function observe(body: unknown): void {
  if (isRecord(body) && Object.hasOwn(body, "mirrored") && body.mirrored !== false) mark();
}
