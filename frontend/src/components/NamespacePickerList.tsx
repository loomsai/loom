import {
  lazy,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { listMine, isAuthDisabled, type MyNamespaceEntry, type WhoAmI } from "../api";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { withdrawRequest } from "../lib/membership";
import { WILDCARD_NAMESPACE, isCollectionName, roleWord, withReached } from "../lib/namespace";
import { withdrawWords } from "../lib/namespaceUpdate";
import { nameFamilies } from "../lib/nameFamilies";
import { isSystemKind } from "../lib/format";
import { parseChTime } from "../lib/chTime";
import { isNamespaceAdmin } from "../lib/role";
import { holdsDirectRow, manageLine, ROLE_LOADING, unreadLine } from "../lib/callReason";
import { toast, toastError } from "./Toast";
import { confirmAction } from "./ConfirmDialog";
import { Loading, Tip, Unavailable } from "./ui";

// Each loads when first opened.
const CreateNamespaceDialog = lazy(() =>
  import("../flows/CreateNamespaceDialog").then((m) => ({ default: m.CreateNamespaceDialog })),
);
const MembersDialog = lazy(() => import("../flows/MembersDialog").then((m) => ({ default: m.MembersDialog })));

/** What the panel's footer opens once the panel has closed: the create dialog, or the
 *  members dialog on a namespace's add field (with its kind from the panel's read, else from
 *  the stored rows). */
export type PickerDialogOpen = { create: true } | { invite: string; kind?: MyNamespaceEntry["kind"] };

/** The footer's dialog, drawn by the picker: the panel unmounts as it closes. */
export function PickerDialog({
  dialog,
  onClose,
  triggerRef,
}: {
  dialog: PickerDialogOpen;
  onClose: () => void;
  /** The picker's trigger: the focus returns there, the panel's button being gone. */
  triggerRef: RefObject<HTMLButtonElement>;
}) {
  const identity = useStore((s) => s.identity);
  if (!identity) return null;
  const onOpenChange = (v: boolean) => {
    if (!v) onClose();
  };
  const toTrigger = (e: Event) => {
    e.preventDefault();
    triggerRef.current?.focus();
  };
  // The picker's Suspense holds these too.
  return "invite" in dialog ? (
    <MembersDialog
      open={true}
      onOpenChange={onOpenChange}
      org={identity.org}
      namespace={dialog.invite}
      kind={dialog.kind}
      startAdding
      onCloseAutoFocus={toTrigger}
    />
  ) : (
    <CreateNamespaceDialog open={true} onOpenChange={onOpenChange} onCloseAutoFocus={toTrigger} />
  );
}

/**
 * The namespace picker's open panel: the search, the list and its footer
 * (`NamespacePicker` draws the trigger and loads this the first time it is needed). Sections
 * by role (you own → joined → other), sort by recency within section, badges for
 * visibility, and a hide-system-namespaces toggle so bench artefacts don't drown out a
 * user's actual namespaces. Memory namespaces whose names share a prefix (`u-`, a
 * deployment's own scheme, per owner when the names carry its uuid) fold into a group per
 * prefix, as repositories and tracker records do. It mounts as the popover opens, so each
 * open starts folded, with the search empty.
 */
export function NamespacePickerList({
  inputRef,
  triggerRef,
  onPick,
  onClose,
  onCreate,
  onInvite,
}: {
  /** The search field, which the popover focuses as it opens. */
  inputRef: RefObject<HTMLInputElement>;
  /** The picker's trigger, which holds the focus while this panel loads. */
  triggerRef: RefObject<HTMLButtonElement>;
  onPick: (namespace: string) => void;
  /** Close the popover (before a jump to Namespaces in your org). */
  onClose: () => void;
  /** Close the popover and open the create dialog. */
  onCreate: () => void;
  /** Close the popover and open the members dialog on `namespace`'s add field. */
  onInvite: (namespace: string, kind?: MyNamespaceEntry["kind"]) => void;
}) {
  const whoami = useStore((s) => s.whoami);
  const identity = useStore((s) => s.identity);
  const setView = useStore((s) => s.setView);
  // The rows the app already fetched at boot (App.tsx) seed the list until the picker's
  // own read lands, so a token whose access is grants only (no claim) has a picker at all
  // — and its code/QA rows carry their kind tag from the first paint.
  const stored = useStore((s) => s.myNamespaces);
  const reached = useStore((s) => s.reachedNamespaces);
  const orgRows = useStore((s) => s.orgNamespaces);
  const [query, setQuery] = useState("");
  const [showSystem, setShowSystem] = useState(false);
  const [rows, setRows] = useState<MyNamespaceEntry[] | null>(null);
  // list_mine failed: the panel lists the stored rows, and Invite judges by them.
  const [unread, setUnread] = useState(false);
  // Keyed by group: "code", "tracker" or a name prefix ("team-").
  const [openGroups, setOpenGroups] = useState<Record<string, boolean>>({});
  const [showAll, setShowAll] = useState<Record<string, boolean>>({});
  // A group someone folded or opened while searching: it overrides the search's own opening
  // until the search is cleared.
  const [searchOpen, setSearchOpen] = useState<Record<string, boolean>>({});
  // The row "Show all" hands the focus to, once it is drawn (the button itself goes away).
  const [focusNav, setFocusNav] = useState<string | null>(null);
  // The option that holds the list's one tab stop (the last one focused).
  const [active, setActive] = useState<string | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  // The panel's list_mine reads, numbered as they start: an answer older than the one drawn
  // is dropped, so a slow first read cannot undo a withdraw's newer one.
  const reads = useRef({ started: 0, drawn: 0 });
  const answer = (n: number, draw: () => void) => {
    if (n < reads.current.drawn) return;
    reads.current.drawn = n;
    draw();
  };

  // Read on each open, again when identity.org changes (rare, but happens when a
  // multi-tenant user switches orgs upstream). The shared read: the header, the banner and
  // the search palette ask the same question on the same page.
  useEffect(() => {
    if (!identity) return;
    const n = ++reads.current.started;
    sharedMine(identity.org)
      .then((r) =>
        answer(n, () => {
          setRows(r);
          setUnread(false);
        }),
      )
      .catch(() =>
        answer(n, () => {
          setRows([]);
          setUnread(true);
        }),
      );
  }, [identity?.org]);

  const current = identity?.namespace || "—";
  // The stored rows until the panel's read lands, and again if it fails; the panel's read
  // keeps the namespaces the reach added (`reachedNamespaces`), as the stored rows do. An
  // org admin's org namespaces (`orgNamespaces`) follow the rows that do not name them.
  const known = useMemo(() => {
    const own = unread ? (stored ?? []) : rows ? withReached(rows, reached) : stored;
    return own && withReached(own, orgRows);
  }, [unread, stored, rows, reached, orgRows]);
  const currentRow = known?.find((r) => r.namespace === current);

  // The search field takes the focus: the popover finds none to focus while this panel
  // still loads. Only from where the open left it (the trigger, or nothing): someone who
  // moved on meanwhile keeps their place.
  useEffect(() => {
    const focused = document.activeElement;
    if (!focused || focused === document.body || focused === triggerRef.current) inputRef.current?.focus();
  }, []);

  // list_mine lists every claim the token still reaches; one it leaves out (a soft-deleted
  // namespace a sign-in names for its take-back, one a revoked grant caps) is not offered.
  // Only when no list could be read do the token's claims stand in for it.
  const fromClaims: MyNamespaceEntry[] = (whoami?.namespaces || [])
    .filter((ns) => ns !== WILDCARD_NAMESPACE) // an access wildcard, never a namespace to switch into
    .map((ns) => ({
      namespace: ns,
      role: "jwt",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
    }));
  const allRows = unread && stored === null ? fromClaims : known;

  // A system / bench namespace: the server's `kind` when it sends one
  // (qa, bench — kept on the namespaces row); the name-shape heuristic only for rows
  // without a kind. Bench-shaped names look like "dx-a1b2c3" (2–4 letters + hex) or
  // "test-*", "snap-*", etc. A tracker namespace the user holds a claim for is not
  // hidden: the Explorer's Patterns mode lives on it and on the code namespaces bound to
  // it; only bench artefacts fold under "system".
  const isSystemShaped = (r: MyNamespaceEntry): boolean => {
    if (r.kind) return isSystemKind(r.kind) && r.kind !== "qa";
    return (
      /^[a-z]{2,4}-[a-f0-9]{6,}$/.test(r.namespace) ||
      /^(test|snap|src|trace|mb|sh|kbd|onboard|bx|ax|cx|dx)-/.test(r.namespace)
    );
  };

  // Every row the list may show, before the search: `*` is an access wildcard, not a
  // namespace, a collection opens in the Library (the footer links there), and system /
  // bench rows wait behind their toggle.
  const listed = (allRows || []).filter(
    (r) =>
      r.namespace !== WILDCARD_NAMESPACE &&
      !isCollectionName(r.namespace) &&
      (showSystem || !isSystemShaped(r) || r.namespace === current),
  );
  const q = query.toLowerCase();
  const matches = (r: MyNamespaceEntry) =>
    !q || r.namespace.toLowerCase().includes(q) || (r.description || "").toLowerCase().includes(q);

  // Repositories and tracker records each fold into a group of their own, told apart by the
  // server's `kind` alone (a name is free text); memory namespaces whose names share a
  // token prefix fold into one per prefix (`nameFamilies`). The names decide the groups, so
  // a keystroke in the search reworks none of them.
  // A memory row the reach added (an org admin's org namespaces, a link it opened) is no
  // claim or grant: those fold into a group of their own, before the name families.
  const reachedRows = useMemo(() => new Set([...reached, ...orgRows]), [reached, orgRows]);
  const memoryNames = listed.filter((r) => !kindGroup(r) && !reachedRows.has(r)).map((r) => r.namespace);
  const families = useMemo(() => nameFamilies(memoryNames), [memoryNames.join("\n")]);
  const groupOf = (r: MyNamespaceEntry | undefined): string | null => {
    if (!r) return null;
    return kindGroup(r) ?? (reachedRows.has(r) ? ORG_GROUP : (families.get(r.namespace) ?? null));
  };
  const currentGroup = groupOf(listed.find((r) => r.namespace === current));
  // Each open starts folded, except the group the current namespace is in as it opens; a
  // group someone folds or opens keeps that (`openGroups`). Boot's rows decide that group at
  // once when they put the current namespace in one, and this panel's own read decides it
  // for good as it answers: boot's rows may be stale, or missing.
  const openAtFirst = useRef<{ group: string | null; settled: boolean }>({ group: null, settled: false });
  if (!openAtFirst.current.settled && (currentGroup !== null || rows !== null)) {
    openAtFirst.current = { group: currentGroup, settled: rows !== null };
  }
  // One pass: the memory namespaces outside every group (by role, below), and each group's.
  const memory: MyNamespaceEntry[] = [];
  const byGroup = new Map<string, MyNamespaceEntry[]>();
  for (const r of listed) {
    const g = groupOf(r);
    if (!g) memory.push(r);
    else if (byGroup.has(g)) byGroup.get(g)?.push(r);
    else byGroup.set(g, [r]);
  }
  const byRole = (roles: MyNamespaceEntry["role"][]) => memory.filter((r) => roles.includes(r.role));
  const owned = byRole(["admin"]);
  const joined = byRole(["writer", "viewer"]);
  const transient = byRole(["jwt"]);
  // Joined anything, grouped or not: the link to public namespaces moves from the list to the footer.
  const hasJoined = listed.some((r) => !kindGroup(r) && r.role !== "admin");
  // With auth off one person uses the server: there is no one to invite and nothing to join.
  const shared = !isAuthDisabled();

  // Sort each group: current selection first, then most-recently-joined.
  const sort = (arr: MyNamespaceEntry[]) =>
    arr.filter(matches).sort((a, b) => {
      if (a.namespace === current) return -1;
      if (b.namespace === current) return 1;
      const at = parseChTime(a.joined_at)?.getTime() ?? 0;
      const bt = parseChTime(b.joined_at)?.getTime() ?? 0;
      return bt - at;
    });
  // A group's rows: current first, then by name.
  const sortByName = (arr: MyNamespaceEntry[]) =>
    arr
      .filter(matches)
      .sort((a, b) =>
        a.namespace === current ? -1 : b.namespace === current ? 1 : a.namespace.localeCompare(b.namespace),
      );

  const sections = [
    { title: "Your namespaces", all: owned, rows: sort(owned) },
    { title: "Joined", all: joined, rows: sort(joined) },
    { title: "From your token", all: transient, rows: sort(transient) },
  ];
  // A group is open while a search has matches in it (unless someone folded it), or once
  // someone opened it. Name families come first, by prefix: they are memory namespaces.
  const groups = [...[...new Set(families.values())].sort(), ...KIND_GROUPS, ORG_GROUP]
    .map((g) => {
      const all = byGroup.get(g) ?? [];
      const rows = sortByName(all);
      // The org's group starts open too: its first rows show, then "Show all N".
      const expanded = q
        ? (searchOpen[g] ?? rows.length > 0)
        : (openGroups[g] ?? (g === openAtFirst.current.group || g === ORG_GROUP));
      const shown = expanded ? (showAll[g] ? rows : rows.slice(0, GROUP_CAP)) : [];
      return { g, all, rows, expanded, shown, more: expanded && rows.length > shown.length };
    })
    .filter((x) => (q ? x.rows.length > 0 : x.all.length > 0));
  const nothing = sections.every((s) => s.rows.length === 0) && groups.length === 0;

  // One roving tab stop over the options and the group buttons, in the order drawn. A
  // pending request's withdraw button is a tab stop of its own: an action, not an option.
  const navKeys = [
    ...sections.flatMap((s) => s.rows.map((r) => `ns:${r.namespace}`)),
    ...groups.flatMap((x) => [
      `group:${x.g}`,
      ...x.shown.map((r) => `ns:${r.namespace}`),
      ...(x.more ? [`more:${x.g}`] : []),
    ]),
  ];
  const tabStop =
    active && navKeys.includes(active) ? active : navKeys.includes(`ns:${current}`) ? `ns:${current}` : navKeys[0];
  const tabIndexOf = (key: string) => (key === tabStop ? 0 : -1);
  const [fade, updateFade] = useScrollFade(listRef, [known, query, openGroups, searchOpen, showAll, showSystem]);

  useLayoutEffect(() => {
    if (!focusNav) return;
    listRef.current?.querySelector<HTMLElement>(`[data-nav="${CSS.escape(focusNav)}"]`)?.focus();
    setFocusNav(null);
  }, [focusNav]);

  const systemHiddenCount = !showSystem
    ? (allRows || []).filter((r) => isSystemShaped(r) && r.namespace !== current).length
    : 0;

  const onCancelPending = async (ns: string, word: string, kind?: string) => {
    if (!identity) return;
    if (
      !(await confirmAction({
        title: `Withdraw your ${word} request on ${ns}?`,
        // Only a member's request carries a pending role: it waits beside their grant.
        message: withdrawWords({ held: true, kind }),
        confirmLabel: "Withdraw",
      }))
    )
      return;
    try {
      await withdrawRequest(identity.org, ns);
      toast(`Withdrew ${word} request`, "ok");
      invalidateShared("mine:");
      // A read that lands ends a failed one's fallback to the stored rows; one that fails
      // leaves the list as it is.
      const n = ++reads.current.started;
      listMine(identity.org)
        .then((r) =>
          answer(n, () => {
            setRows(r);
            setUnread(false);
          }),
        )
        .catch(() => undefined);
    } catch (err) {
      toastError("Cancel failed", err);
    }
  };

  // Up / Down / Home / End rove over the list; Up from the first option returns to the search.
  const navItems = () => [...(listRef.current?.querySelectorAll<HTMLElement>("[data-nav]") ?? [])];
  const onListKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const items = navItems();
    const i = items.indexOf(e.target as HTMLElement);
    if (i < 0) return;
    const to =
      e.key === "ArrowDown"
        ? Math.min(i + 1, items.length - 1)
        : e.key === "ArrowUp"
          ? i - 1
          : e.key === "Home"
            ? 0
            : e.key === "End"
              ? items.length - 1
              : null;
    if (to === null) return;
    e.preventDefault();
    if (to < 0) inputRef.current?.focus();
    else items[to].focus();
  };
  const rowProps = { current, onPick, onCancelPending, tabIndexOf };

  return (
    <>
      <SearchField
        aria-label="Search namespaces"
        ref={inputRef}
        value={query}
        onChange={(v) => {
          setQuery(v);
          if (!v) setSearchOpen({});
        }}
        placeholder="Search namespaces…"
        // Down moves into the list, to its tab stop.
        onKeyDown={(e) => {
          if (e.key !== "ArrowDown") return;
          const items = navItems();
          const stop = items.find((el) => el.tabIndex === 0) ?? items[0];
          if (!stop) return;
          e.preventDefault();
          stop.focus();
        }}
      />

      {/* biome-ignore lint/a11y/noStaticElementInteractions: the roving focus of the options inside (APG listbox-like, without role=listbox: the group buttons cannot live in one) */}
      {/* biome-ignore lint/a11y/noNoninteractiveElementInteractions: the same roving focus; the keys go to the buttons inside */}
      <div
        ref={listRef}
        // Stretched across the popover: its panel is a column flex that aligns to the start,
        // and the rows' hover and current fills span the list. It clips its overflow: 4 px
        // above and below keep the rings of the first and last controls whole.
        className="scroll-fade self-stretch flex-1 overflow-y-auto -mx-2 py-1"
        data-fade={fade}
        onScroll={updateFade}
        onKeyDown={onListKey}
        onFocus={(e) => {
          const key = (e.target as HTMLElement).dataset.nav;
          if (key) setActive(key);
        }}
      >
        {known === null && <Loading label="Loading namespaces" />}
        {known != null && nothing && (
          <div className="text-xs text-text-muted p-3 text-center">
            {query ? `No namespaces match ‘${query}’` : "No namespaces available."}
          </div>
        )}
        {sections.map((sec) => (
          <Section key={sec.title} title={sec.title} total={sec.all.length} searching={!!q} rows={sec.rows}>
            {sec.rows.map((r) => (
              <NamespaceRow key={r.namespace} r={r} {...rowProps} />
            ))}
          </Section>
        ))}
        {shared && known != null && !hasJoined && !query && (
          // 4 px of room on each side: the list clips its overflow, and the button's ring is
          // drawn outside it.
          <div className="p-1">
            <Button
              type="empty"
              htmlType="button"
              iconLeft="globe"
              align="left"
              fillWidth
              onClick={() => {
                onClose();
                setView("browse");
              }}
            >
              Find public namespaces to join
            </Button>
          </div>
        )}
        {groups.map((x) => (
          <GroupDisclosure
            key={x.g}
            group={x.g}
            {...groupMeta(x.g)}
            total={x.all.length}
            matched={x.rows.length}
            searching={!!q}
            expanded={x.expanded}
            tabIndex={tabIndexOf(`group:${x.g}`)}
            onToggle={() =>
              q
                ? setSearchOpen((o) => ({ ...o, [x.g]: !x.expanded }))
                : setOpenGroups((o) => ({ ...o, [x.g]: !x.expanded }))
            }
          >
            {x.g === "code" && <p className="px-2 py-1 text-xs text-text-muted">Code that Loom indexes, read-only.</p>}
            {x.shown.map((r) => (
              <NamespaceRow key={r.namespace} r={r} {...rowProps} kindRow />
            ))}
            {x.more && (
              <Button
                type="empty"
                htmlType="button"
                align="left"
                fillWidth
                data-nav={`more:${x.g}`}
                tabIndex={tabIndexOf(`more:${x.g}`)}
                onClick={() => {
                  setShowAll((m) => ({ ...m, [x.g]: true }));
                  setFocusNav(`ns:${x.rows[x.shown.length].namespace}`);
                }}
              >
                {`Show all ${x.rows.length}`}
              </Button>
            )}
          </GroupDisclosure>
        ))}
      </div>

      <div className="self-stretch flex flex-col items-stretch border-t border-border pt-2 -mx-2">
        {systemHiddenCount > 0 && (
          <Button type="empty" htmlType="button" align="left" onClick={() => setShowSystem(true)}>
            Show {systemHiddenCount} system / bench namespace{systemHiddenCount === 1 ? "" : "s"}
          </Button>
        )}
        {showSystem && (
          <Button type="empty" htmlType="button" align="left" onClick={() => setShowSystem(false)}>
            Hide system namespaces
          </Button>
        )}
        {/* Finding a public namespace to join is part of picking one, so Namespaces in your
          org is reached from here, not from the rail. One call to action: the empty list
          above already carries it. */}
        {shared && known != null && (hasJoined || !!query) && (
          <Button
            type="empty"
            htmlType="button"
            iconLeft="globe"
            align="left"
            onClick={() => {
              onClose();
              setView("browse");
            }}
          >
            Find public namespaces to join
          </Button>
        )}
        {/* Inviting is offered where the namespace is picked, for the one in use; the name is
          in the trigger above, so the label stays one line whatever its length. */}
        {shared && known != null && current !== "—" && (
          <Unavailable reason={inviteReason(whoami, known, current, { loading: rows === null, unread })}>
            <Button
              type="empty"
              htmlType="button"
              iconLeft="users"
              align="left"
              onClick={() => onInvite(current, currentRow?.kind)}
            >
              Invite people to this namespace
            </Button>
          </Unavailable>
        )}
        <Button type="empty" htmlType="button" iconLeft="plus" align="left" onClick={onCreate}>
          Create namespace
        </Button>
        <Button
          type="empty"
          htmlType="button"
          iconLeft="folder-open"
          align="left"
          onClick={() => {
            onClose();
            setView("knowledge");
          }}
        >
          Open collections in Documents
        </Button>
        {/* One line: a taller footer shrinks the list and gives it a scrollbar. The button above
            says where collections are. */}
        <p className="px-3 pt-1 text-xs text-text-muted">A namespace holds memories, code or tracker data.</p>
      </div>
    </>
  );
}

type KindGroup = "code" | "tracker";
const KIND_GROUPS: KindGroup[] = ["code", "tracker"];
/** The group of the rows the reach added; a name family's key ends in a hyphen. */
const ORG_GROUP = "org";
const GROUP_META: Record<string, { title: string; icon: IconName }> = {
  code: { title: "Repositories", icon: "code" },
  tracker: { title: "Tracker records", icon: "flag" },
  [ORG_GROUP]: { title: "Other namespaces in your org", icon: "building" },
};
// An open group shows this many rows, then "Show all N".
const GROUP_CAP = 8;

/** Why Invite is unavailable on `namespace`, as its members dialog says it (`manageLine`); null for an admin of
 *  it. Without a row in `known`, its role waits on the panel's read, or that read failed. */
function inviteReason(
  whoami: WhoAmI | null,
  known: MyNamespaceEntry[],
  namespace: string,
  read: { loading: boolean; unread: boolean },
): string | null {
  if (isNamespaceAdmin(whoami, known, namespace)) return null;
  const row = known.find((r) => r.namespace === namespace);
  if (!row && read.loading) return ROLE_LOADING;
  if (!row && read.unread) return unreadLine(false, namespace);
  return manageLine(whoami, holdsDirectRow(known, namespace), row?.kind === "code", namespace, row?.token_role);
}

/** The folded group a row belongs in, from the server's `kind`; a collection is set apart
 *  before this by its reserved `col-` prefix. */
function kindGroup(r: MyNamespaceEntry | undefined): KindGroup | null {
  if (r?.kind === "code") return "code";
  if (r?.kind === "qa" || r?.kind === "tracker") return "tracker";
  return null;
}

/** A group's title and icon: a kind's own, or a name family's shared prefix ("team-…"). */
function groupMeta(group: string): { title: string; icon: IconName } {
  return GROUP_META[group] ?? { title: `${group}…`, icon: "folder-closed" };
}

/** "3" — or, while searching, "1 of 3": the group's total, never only the matches. */
function countLabel(matched: number, total: number, searching: boolean): string {
  return searching ? `${matched} of ${total}` : String(total);
}

/** True / false per edge while the list scrolls past it, for the fade mask (styles.css `.scroll-fade`). */
function useScrollFade(ref: RefObject<HTMLElement | null>, deps: unknown[]) {
  const [fade, setFade] = useState<"top" | "bottom" | "both" | undefined>();
  const update = () => {
    const el = ref.current;
    if (!el) return;
    const top = el.scrollTop > 1;
    const bottom = el.scrollTop + el.clientHeight < el.scrollHeight - 1;
    setFade(top && bottom ? "both" : top ? "top" : bottom ? "bottom" : undefined);
  };
  useLayoutEffect(update, deps);
  return [fade, update] as const;
}

function Section({
  title,
  total,
  searching,
  rows,
  children,
}: {
  title: string;
  total: number;
  searching: boolean;
  rows: MyNamespaceEntry[];
  children: ReactNode;
}) {
  const id = useId();
  if (rows.length === 0) return null;
  return (
    <section aria-labelledby={id} className="mb-2 last:mb-0">
      <div id={id} className="section-label px-2 pt-1 pb-0.5">
        {title} <span className="tabular">({countLabel(rows.length, total, searching)})</span>
      </div>
      {children}
    </section>
  );
}

/** A folded group: a native disclosure button, then its rows when open. */
function GroupDisclosure({
  group,
  title,
  icon,
  total,
  matched,
  searching,
  expanded,
  tabIndex,
  onToggle,
  children,
}: {
  group: string;
  title: string;
  icon: IconName;
  total: number;
  matched: number;
  searching: boolean;
  expanded: boolean;
  tabIndex: number;
  onToggle: () => void;
  children: ReactNode;
}) {
  const id = useId();
  return (
    <section aria-labelledby={`${id}-label`} className="mb-2 last:mb-0">
      <button
        type="button"
        data-nav={`group:${group}`}
        tabIndex={tabIndex}
        aria-expanded={expanded}
        aria-controls={`${id}-rows`}
        onClick={onToggle}
        className="ns-row w-full flex items-center gap-2 px-2 py-1.5 rounded-sm text-left text-sm text-text"
      >
        <Icon name={icon} size="sm" aria-hidden="true" />
        <span id={`${id}-label`} className="min-w-0 truncate font-medium">
          {title}
        </span>
        <span className="text-xs text-text-muted tabular">{countLabel(matched, total, searching)}</span>
        <Icon name="chevron-right" size="xs" aria-hidden="true" className={`ml-auto ${expanded ? "rotate-90" : ""}`} />
      </button>
      <div id={`${id}-rows`} hidden={!expanded}>
        {expanded && children}
      </div>
    </section>
  );
}

function NamespaceRow({
  r,
  current,
  onPick,
  onCancelPending,
  tabIndexOf,
  kindRow = false,
}: {
  r: MyNamespaceEntry;
  current: string;
  onPick: (ns: string) => void;
  onCancelPending: (ns: string, word: string, kind?: string) => void;
  tabIndexOf: (key: string) => number;
  /** A grouped row (a code index, a tracker record, a member of a name family): its name is
   *  an identifier, in code, on the second line under its description when it has one. */
  kindRow?: boolean;
}) {
  const active = r.namespace === current;
  // The role asked for, in the namespace's words: a label, not a role value.
  const pendingWord = r.pending_role && roleWord(r.kind, r.pending_role);
  const name = kindRow ? <code className="font-mono">{r.namespace}</code> : r.namespace;
  const [first, second] = kindRow && r.description ? [r.description, name] : [name, r.description];
  return (
    <div className="ns-row flex items-center gap-1 rounded-sm" data-current={active || undefined}>
      <button
        type="button"
        data-nav={`ns:${r.namespace}`}
        tabIndex={tabIndexOf(`ns:${r.namespace}`)}
        onClick={() => onPick(r.namespace)}
        aria-current={active ? "true" : undefined}
        className="flex-1 min-w-0 text-left flex items-center gap-2 px-2 py-1.5 rounded-sm text-text"
      >
        <RoleIcon role={r.role} kind={r.kind} status={r.status} tokenRole={r.token_role} />
        <span className="flex-1 min-w-0">
          <span className="text-sm truncate block">{first}</span>
          {second && <span className="text-xs text-text-muted truncate block">{second}</span>}
        </span>
        {r.in_sessions === false && <Badge text="Not in your sessions" state="info" size="sm" />}
        <VisibilityBadge v={r.visibility} />
      </button>
      {pendingWord && (
        <Tip
          content={
            r.pending_admins && r.pending_admins.length > 0
              ? `${pendingWord} request awaiting approval from: ${r.pending_admins.join(", ")} — click to withdraw`
              : `${pendingWord} request awaiting ${roleWord(r.kind, "admin")} approval — click to withdraw`
          }
        >
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => onCancelPending(r.namespace, pendingWord, r.kind)}
            // 4 px of room on its right for its focus ring: the list clips its overflow.
            className="shrink-0 mr-1"
          >
            {`pending ${pendingWord}`}
          </Button>
        </Tip>
      )}
    </div>
  );
}

function RoleIcon({
  role,
  kind,
  status,
  tokenRole,
}: {
  role: MyNamespaceEntry["role"];
  kind?: MyNamespaceEntry["kind"];
  status?: MyNamespaceEntry["status"];
  tokenRole?: MyNamespaceEntry["token_role"];
}) {
  // A request with no grant beside it gives no access until it is approved.
  if (status === "pending") {
    return (
      <Icon name="user" size="xs" color="var(--color-text-muted)" aria-label={`Your ${roleWord(kind, role)} request`} />
    );
  }
  const word = roleWord(kind, role);
  const token = tokenRole ? `Your token's access: ${roleWord(kind, tokenRole)}` : "Your token's access";
  const label = role === "jwt" ? token : `You're ${word === "admin" ? "an" : "a"} ${word}`;
  return (
    <Icon name={role === "admin" ? "star" : "user"} size="xs" color="var(--color-text-muted)" aria-label={label} />
  );
}

function VisibilityBadge({ v }: { v: MyNamespaceEntry["visibility"] }) {
  if (v === "public") {
    return <Icon name="globe" size="xs" color="var(--color-text-muted)" aria-label="Public" />;
  }
  return <Icon name="lock" size="xs" color="var(--color-text-muted)" aria-label="Private" />;
}
