// A test home whose machine already showed the switches notice, so a test of
// what one session start prints sees only the notices it is about.
import { compose, durableStateDir } from "../lib/attention.mjs";
import { SWITCHES_NOTICE } from "../lib/session-switches.mjs";

/** Mark the switches notice shown under `home`, through compose's own marker. */
export function switchesShown(home) {
  compose({ notices: [SWITCHES_NOTICE], durable: durableStateDir({ HOME: home }) });
}
