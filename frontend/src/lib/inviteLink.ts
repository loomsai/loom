// An invitation link (`/spaces#invite=<secret>&org=…&namespace=…`), taken out of the address
// into this tab's session by Namespaces in your org, which offers to accept it. A password
// sign-in reloads the page, fragment and all; single sign-on makes no link.

import { NAMESPACE_NAME } from "./namespace";

/** The session key for an invitation link's `{ secret, org, namespace, keeper }`. */
export const INVITE_LINK = "loom_invite_v1";

/** A signed-in person: who the page is, and who a link it takes is kept for. */
export interface Keeper {
  subject: string;
  org: string;
}

export interface InviteLink {
  secret: string;
  org: string;
  namespace: string;
  keeper: Keeper;
}

// Where session storage refuses the link, the page holds it until it reloads.
let held: InviteLink | null = null;

/** The invitation link in the address, when it is whole. */
function linkInAddress(): Omit<InviteLink, "keeper"> | null {
  const { hash } = window.location;
  if (!hash.startsWith("#invite=")) return null;
  const p = new URLSearchParams(hash.slice(1));
  const [secret, org, namespace] = [p.get("invite"), p.get("org"), p.get("namespace")];
  return secret && org && namespace ? { secret, org, namespace } : null;
}

/** The namespace an invitation link in the address names, leaving the link there: the
 *  name when it has a namespace's shape (the link is anyone's to make up), "" when it has
 *  not, null with no link whole enough for `takeInviteLink` to take. */
export function invitedNamespace(): string | null {
  const link = linkInAddress();
  if (!link) return null;
  return NAMESPACE_NAME.test(link.namespace) ? link.namespace : "";
}

/** Take an invitation link out of the address into this tab's session, kept for `keeper`,
 *  the person signed in, and return it. */
export function takeInviteLink(keeper: Keeper): InviteLink | null {
  const { hash, pathname, search } = window.location;
  if (!hash.startsWith("#invite=")) return null;
  const found = linkInAddress();
  history.replaceState(history.state, "", pathname + search);
  if (!found) return null;
  const link = { ...found, keeper };
  keep(link);
  return link;
}

function keep(link: InviteLink): void {
  try {
    sessionStorage.setItem(INVITE_LINK, JSON.stringify(link));
    held = null;
  } catch {
    held = link;
  }
}

function stored(): InviteLink | null {
  if (held) return held;
  try {
    const v = JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null") as Partial<InviteLink> | null;
    const k = v?.keeper;
    if (
      v &&
      typeof v.secret === "string" &&
      typeof v.org === "string" &&
      typeof v.namespace === "string" &&
      typeof k?.subject === "string" &&
      typeof k.org === "string"
    ) {
      return { secret: v.secret, org: v.org, namespace: v.namespace, keeper: { subject: k.subject, org: k.org } };
    }
  } catch {
    /* unreadable or no session storage */
  }
  return null;
}

/** The link this tab keeps for `who`, the person signed in, if any. The link admits whoever
 *  opens it, so it is shown only to its keeper: one kept for someone else in `who`'s org is
 *  dropped unread, since however that person left the tab, the next account signed in there
 *  is not the one it was sent to. A link its keeper opened in another org waits for the org
 *  it names, which it asks to be signed in to; the first account signed in there to read it
 *  becomes its keeper. Any other org sees nothing, and the link stays for its keeper. */
export function keptInviteLink(who: Keeper): InviteLink | null {
  const kept = stored();
  if (!kept) return null;
  if (kept.keeper.subject === who.subject && kept.keeper.org === who.org) return kept;
  if (kept.keeper.org === who.org) {
    dropInviteLink(kept.secret);
    return null;
  }
  if (kept.org !== who.org) return null;
  const rekept = { ...kept, keeper: who };
  keep(rekept);
  return rekept;
}

/** Forget `secret`'s link, and not one opened since; with a held link, also the older one
 *  storage kept, which it replaced. */
export function dropInviteLink(secret: string): void {
  if (stored()?.secret !== secret) return;
  held = null;
  try {
    sessionStorage.removeItem(INVITE_LINK);
  } catch {
    /* no session storage: nothing was kept */
  }
}
