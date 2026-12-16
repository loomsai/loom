import type { MyNamespaceEntry, WhoAmI } from "../api";
import { isServiceSubject } from "./grantSubject";
import { parseChTime } from "./chTime";
import { hasPlatformAdminClaim } from "./role";
import type { View } from "./state";

/**
 * Which namespace the dashboard lands on.
 *
 * The JWT `namespaces` claim is an access list, not a preference: its
 * first entry is whatever the token minter wrote first (a bot corpus
 * such as a public shared namespace, or the wildcard `*`). Landing
 * there showed people someone else's memories, and `*` became a
 * literal namespace name that every query then read as
 * `WHERE namespace = '*'` — an empty dashboard with no error.
 *
 * Order, first match wins, never a collection (`col-…`, which the Library holds):
 *   1. the saved pick, if the user can still reach it;
 *   2. a namespace the user administers — `namespace.list_mine` carries
 *      no owner field, so `role === "admin"` is the owner signal; the
 *      server's auto-claimed `personal-*` row first, then the oldest
 *      admin grant (the one the user created first);
 *   3. the first claim that names a real namespace;
 *   4. nothing — the caller lands on the Library when the account reads a shared
 *      collection, else on Setup; it never invents a name.
 *
 * Code indexes and tracker namespaces (`kind` code / qa) are reference data,
 * never a memory identity and never the landing *default* while a memory namespace is
 * reachable; a claim on one is still reachable — a saved pick of `code-clickhouse` is
 * honoured, because the Explorer's Patterns mode lives there. `*` is never a namespace
 * name.
 *
 * A token that names ONLY code and/or QA namespaces — a QA team, a reviewer, a code-index
 * service account — is a real persona, not a misconfiguration. On the bare root it lands on
 * Repositories (`landingTarget`) with the picker on its first reachable code or tracker
 * namespace (code before qa, alphabetical within); one that reaches only shared
 * collections lands on the Library, and one that reaches nothing else, or only its own
 * collection, lands on Setup. An explicit path always wins (`deepLinkNamespace`): a deep
 * link keeps its view, and when the default-namespace chain finds no namespace the view
 * takes the first reachable namespace of the kind it needs — a memory view a memory one
 * (none → its own empty state), every other view a code or QA one.
 */
export const WILDCARD_NAMESPACE = "*";

/** A namespace name as the server takes one (`server/core/naming.py`): 1–128 lowercase
 *  letters, digits and hyphens, starting with a letter or digit. */
export const NAMESPACE_NAME = /^[a-z0-9][a-z0-9-]{0,127}$/;

/** A role as a repository names it: viewer is reader, admin is maintainer. */
export const repoRoleWord = (role: string) => (role === "viewer" ? "reader" : role === "admin" ? "maintainer" : role);

/** A role as a namespace of `kind` names it, as the server's `role_word` does. */
export const roleWord = (kind: string | undefined, role: string) => (kind === "code" ? repoRoleWord(role) : role);

/** How the caller's token stands to a grant row on `ns` (`authz.claim_cap`). `claimed`: the
 *  token names `ns`, and a row there caps all it reaches. `uncapped`: it may reach what no row
 *  of its own caps, which the dashboard cannot see: platform authority (a platform admin reads
 *  a restricted repository), a `*` claim that does not name `ns` (none reads a restricted
 *  namespace), or a service account's (an `sa:` subject), which reads through its creator's
 *  live grant: a delegated token always (`authz._check_delegated`; every one a client holds
 *  has such a subject), and an account that inherits its creator's grants wherever its own
 *  row grants nothing live (`authz._grant_role`), which no token shows. The server reads a
 *  creator for no other subject, so a person's token is capped whatever its `sa` claim says
 *  (`loom mint-token` sets it unless told otherwise). */
export function claimStanding(whoami: WhoAmI | null, ns: string): { claimed: boolean; uncapped: boolean } {
  const unseen = hasPlatformAdminClaim(whoami) || isServiceSubject(whoami?.subject);
  const named = whoami?.namespaces ?? [];
  const names = named.includes(ns);
  return { claimed: !unseen && names, uncapped: unseen || (!names && named.includes(WILDCARD_NAMESPACE)) };
}

/** What withdrawing a request leaves: a member keeps the role they hold, and anyone else had
 *  only the request. A token that names the namespace stays capped by the withdrawn row, which
 *  goes unsaid on a repository: one readable by its org admits the token before any row caps
 *  it. A repository's admins are its maintainers. */
export const withdrawWords = ({ held, claimed = false, kind }: { held: boolean; claimed?: boolean; kind?: string }) => {
  const admin = roleWord(kind, "admin");
  return held
    ? `Keeps your current access; the request just leaves the ${admin} queue.`
    : `The ${admin}s stop seeing it.${claimed && kind !== "code" ? " Your token's access here does not come back: the withdrawn request still caps it." : ""} You can ask again any time.`;
};

/** A collection's name starts with this (server/core/principals.py COLLECTION_PREFIX). */
export const COLLECTION_PREFIX = "col-";

/** Whether `name` is a collection's name (`col-…`, server/auth/sharing.py), as a link may
 *  name one: anything else a link carries is not shown. */
export function isCollectionName(name: string | null | undefined): name is string {
  return !!name && name.startsWith(COLLECTION_PREFIX) && NAMESPACE_NAME.test(name);
}

/** A name the dashboard may switch into: a real namespace, whatever its kind. */
function isReachableNamespace(m: Pick<MyNamespaceEntry, "namespace">): boolean {
  return m.namespace !== WILDCARD_NAMESPACE && m.namespace !== "";
}

/** A reference-data kind: a code index or a tracker namespace. */
export function isReferenceKind(kind: MyNamespaceEntry["kind"] | string | null | undefined): boolean {
  // the tracker registry still writes kind "qa" for a tracker namespace
  return kind === "code" || kind === "tracker" || kind === "qa";
}

/** A namespace that may be the memory landing default: reachable and a
 *  memory identity — a repository, a tracker namespace or a collection never is (a
 *  collection opens in the Library, by its reserved `col-` name). */
export function isSelectableNamespace(m: Pick<MyNamespaceEntry, "namespace" | "kind">): boolean {
  return isReachableNamespace(m) && !isReferenceKind(m.kind) && !isCollectionName(m.namespace);
}

/** The server's `kind` for `namespace`, from the membership rows the app holds (list_mine's,
 *  plus the rows platform reach added); undefined when the rows do not name it (or were
 *  never loaded). */
export function kindOf(
  namespace: string,
  mine: readonly MyNamespaceEntry[] | null,
): MyNamespaceEntry["kind"] | undefined {
  return mine?.find((m) => m.namespace === namespace)?.kind;
}

/** True when `namespace` is a name a memory view may read from: non-empty
 *  and not a code or tracker namespace, nor a collection (the Library shows those). An
 *  unknown kind (no membership row, or list_mine failed) reads as memory. */
export function isMemoryNamespace(namespace: string, mine: readonly MyNamespaceEntry[] | null): boolean {
  return (
    namespace !== "" &&
    namespace !== WILDCARD_NAMESPACE &&
    !isCollectionName(namespace) &&
    !isReferenceKind(kindOf(namespace, mine))
  );
}

/** Views that read the memory plane of the picked namespace. Everything else —
 *  Repositories, Graph, Namespaces in your org, Setup, the admin views — reads the org, the code plane
 *  or the tracker plane and works on a code or tracker namespace. */
const MEMORY_VIEWS: ReadonlySet<View> = new Set<View>([
  "memories",
  "recall",
  "copy-rules",
  "profile",
  "knowledge",
  "sharing",
  "sessions",
  "runs",
  // An inbox is owned by a memory namespace.
  "tasks",
]);

export function needsMemoryNamespace(view: View): boolean {
  return MEMORY_VIEWS.has(view);
}

/** Views that read only the picked namespace, of any kind: every op they open with requires
 *  one, so with no namespace picked they have nothing to ask. */
const PICKED_NAMESPACE_VIEWS: ReadonlySet<View> = new Set<View>([
  "skills",
  "graph",
  "admin:review_queue",
  "admin:policies",
  "admin:legal_holds",
  "admin:suites",
]);

export function needsNamespace(view: View): boolean {
  return PICKED_NAMESPACE_VIEWS.has(view);
}

/** The set the picker may switch into: real claims plus the membership rows. */
export function reachableNamespaces(claims: readonly string[], mine: readonly MyNamespaceEntry[]): Set<string> {
  const allowed = new Set(claims.filter((ns) => ns !== WILDCARD_NAMESPACE && ns !== ""));
  for (const m of mine) {
    if (isReachableNamespace(m)) allowed.add(m.namespace);
  }
  return allowed;
}

/** The claims a visit may land on once list_mine has answered: the ones it lists. A claim it
 *  leaves out (a soft-deleted namespace a sign-in names for its take-back, one a revoked grant
 *  caps) opens by link alone. */
export function landableClaims(claims: readonly string[], mine: readonly MyNamespaceEntry[]): string[] {
  return claims.filter((ns) => mine.some((m) => m.namespace === ns));
}

/** list_mine's `rows` plus the reached rows they do not name (`reachedNamespaces` in the store). */
export function withReached(rows: MyNamespaceEntry[], reached: readonly MyNamespaceEntry[]): MyNamespaceEntry[] {
  const extra = reached.filter((r) => !rows.some((m) => m.namespace === r.namespace));
  return extra.length > 0 ? [...rows, ...extra] : rows;
}

/** Whether a link may open `namespace`, from what the picker lists: a claim names it, or an
 *  active row of `mine` does: a grant, a live claim's token row, or a row platform reach
 *  added (`reachedNamespaces` in the store). A pending request reads nothing, and without
 *  rows (list_mine failed) only the claims count. A token whose claim is `*` reads more than
 *  it lists; like the picker, a link to a namespace it does not list finds no access. */
export function canReadNamespace(
  namespace: string,
  claims: readonly string[],
  mine: readonly MyNamespaceEntry[] | null,
): boolean {
  return (
    claims.includes(namespace) || !!mine?.some((m) => m.namespace === namespace && (m.status ?? "active") === "active")
  );
}

/** An end user's personal collection (`col-me-…`, server/core/principals.py's
 *  PERSONAL_PREFIX): opened by its grants only, and it takes no guide. */
export const PERSONAL_COLLECTION_PREFIX = "col-me-";

export function isPersonalCollection(ns: string): boolean {
  return ns.startsWith(PERSONAL_COLLECTION_PREFIX);
}

/** The auto-claimed personal namespace (`personal-<subject>`), the one row a
 *  brand-new account has before it creates or joins anything. */
export function isPersonalNamespace(ns: string): boolean {
  return ns.startsWith("personal-");
}

/** The names single sign-on gives a person's namespace (`_SSO_NAMESPACE_RE` in
 *  server/core/naming.py). */
const SSO_NAMESPACE = /^u-.{1,40}-[0-9a-f]{8}(-[2-6]|-[0-9a-f]{8})?$/;

/** A person's own place, by the server's rule (`is_personal_namespace` in
 *  server/knowledge/app/sources.py): a name of a personal form, or a namespace claimed at
 *  signup, whose registry row names the namespace itself as its owner. */
export function isOwnPlace(ns: string, ownerEmail?: string): boolean {
  return isPersonalNamespace(ns) || isPersonalCollection(ns) || SSO_NAMESPACE.test(ns) || ownerEmail === ns;
}

function ownNamespace(mine: readonly MyNamespaceEntry[]): string | null {
  const admin = mine.filter(
    (m) => m.role === "admin" && (m.status ?? "active") === "active" && isSelectableNamespace(m),
  );
  if (admin.length === 0) return null;
  const personal = admin.find((m) => isPersonalNamespace(m.namespace));
  if (personal) return personal.namespace;
  const grantedAt = (m: MyNamespaceEntry) => parseChTime(m.joined_at)?.getTime() ?? Infinity;
  const byOldestGrant = [...admin].sort((a, b) => grantedAt(a) - grantedAt(b));
  return byOldestGrant[0].namespace;
}

export function landingNamespace(
  saved: string | null,
  claims: readonly string[],
  mine: readonly MyNamespaceEntry[],
): string | null {
  const allowed = reachableNamespaces(claims, mine);
  // A collection is never the header's namespace: a saved one is passed over.
  if (saved && allowed.has(saved) && !isCollectionName(saved)) return saved;
  // A benchmark namespace is a default only when nothing else is reachable: it holds a
  // harness's rows, not the person's.
  const bench = new Set(mine.filter((m) => m.kind === "bench").map((m) => m.namespace));
  const own = ownNamespace(mine.filter((m) => !bench.has(m.namespace)));
  if (own) return own;
  // The first real claim — never a repository, a tracker namespace or a collection by default.
  const reference = new Set(mine.filter((m) => !isSelectableNamespace(m)).map((m) => m.namespace));
  const usable = claims.filter((ns) => allowed.has(ns) && !reference.has(ns) && !isCollectionName(ns));
  return usable.find((ns) => !bench.has(ns)) ?? ownNamespace(mine) ?? usable[0] ?? null;
}

/** The reachable code and tracker namespaces, in the order the dashboard offers
 *  them as a landing: code indexes first, then tracker namespaces, alphabetical
 * within each. The kind comes from list_mine — grant rows and claim-only rows alike carry
 *  it — so a claim with no row is not here. */
export function referenceNamespaces(claims: readonly string[], mine: readonly MyNamespaceEntry[]): string[] {
  const allowed = reachableNamespaces(claims, mine);
  const rank = (kind: MyNamespaceEntry["kind"]) => (kind === "code" ? 0 : 1);
  return mine
    .filter((m) => allowed.has(m.namespace) && isReferenceKind(m.kind) && (m.status ?? "active") === "active")
    .sort((a, b) => rank(a.kind) - rank(b.kind) || a.namespace.localeCompare(b.namespace))
    .map((m) => m.namespace)
    .filter((ns, i, all) => all.indexOf(ns) === i);
}

/** With auth off, where a boot opens: the link's namespace, else the saved pick, when the
 *  picker lists it (a list_mine row, or the default the claims name), else the default. One
 *  the picker does not list is not the single user's, and may have no registry row.
 *  `view` is "code" for a bare root on a code or tracker namespace. */
export function authOffLanding(
  linked: string | null,
  saved: string | null,
  claims: readonly string[],
  mine: readonly MyNamespaceEntry[] | null,
  fallback: string,
): { namespace: string; view: "code" | null } {
  const ns = [linked, saved].find((n) => !!n && !isCollectionName(n) && canReadNamespace(n, claims, mine)) ?? fallback;
  return { namespace: ns, view: isReferenceKind(kindOf(ns, mine)) ? "code" : null };
}

/** Where the bare root lands. `view` is null when the default-namespace chain found a memory
 *  namespace — the caller keeps its own default view for that case. */
export interface LandingTarget {
  view: "code" | "knowledge" | "setup" | null;
  namespace: string | null;
}

export function landingTarget(
  saved: string | null,
  claims: readonly string[],
  mine: readonly MyNamespaceEntry[],
): LandingTarget {
  const ns = landingNamespace(saved, claims, mine);
  if (ns) return { view: isReferenceKind(kindOf(ns, mine)) ? "code" : null, namespace: ns };
  const reference = referenceNamespaces(claims, mine);
  if (reference.length > 0) return { view: "code", namespace: reference[0] };
  return { view: "setup", namespace: null };
}

/** The namespace a deep link opens on: the default-namespace chain when it finds one;
 *  otherwise the first reachable code or tracker namespace for a view that does not need
 *  the memory plane, and nothing for one that does — that view renders its own empty
 *  state. The view itself is never changed by the namespace rule. */
export function deepLinkNamespace(
  view: View,
  saved: string | null,
  claims: readonly string[],
  mine: readonly MyNamespaceEntry[],
): string | null {
  const ns = landingNamespace(saved, claims, mine);
  if (ns) return ns;
  if (needsMemoryNamespace(view)) return null;
  return referenceNamespaces(claims, mine)[0] ?? null;
}
