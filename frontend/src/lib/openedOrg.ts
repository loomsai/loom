import type { WhoAmI } from "../api";
import { replacePage } from "./navigation";
import { canAdministerOrgs } from "./role";

const KEY = "loom_opened_org_v1";

/** The org a platform admin opened from Admin → Orgs, for this tab: the dashboard's calls
 *  name it in place of the token's own org, which the server admits for that role. Null for
 *  every other caller, whatever the tab holds. */
export function openedOrg(whoami: WhoAmI | null): string | null {
  if (!canAdministerOrgs(whoami)) return null;
  try {
    const org = sessionStorage.getItem(KEY);
    return org && org !== whoami?.org ? org : null;
  } catch {
    return null; // fail-quiet: storage refused, the token's own org
  }
}

/** Open `org` in this tab (null: the token's own org again) and load its Users page. */
export function openOrg(org: string | null): void {
  try {
    if (org) sessionStorage.setItem(KEY, org);
    else sessionStorage.removeItem(KEY);
  } catch {
    return; // storage refused: the page would load the same org again
  }
  replacePage("/admin/users");
}
