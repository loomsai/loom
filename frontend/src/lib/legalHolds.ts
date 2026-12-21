// Legal holds in words and links: the one link to a hold, the cause words every surface
// prints for why a document was or will be deleted, what a release or a removal lets go,
// and the copy of a delete, move or edit a hold refused, with the way to the hold.
import { useCallback, useRef, useState } from "react";
import { listLegalHolds, type HoldTargetKind, type LegalHold, type Placement, type WouldRun } from "../api/legalHolds";
import type { ToastAction } from "../components/Toast";
import { ApiError } from "./errors";
import { useAbortableEffect, useMounted } from "./hooks";
import { type NavOptions, useStore } from "./state";

/** The link to a hold: by its namespace and id, since hold numbers restart in each
 *  namespace. `?namespace=` stays the page's. */
export function holdLink(hold: { hold_id: string; namespace: string }, opts: { all?: boolean } = {}): NavOptions {
  return { query: { hold: hold.hold_id, hold_ns: hold.namespace, ...(opts.all ? { all: "1" } : {}) } };
}

// Whether a hold can be placed, per namespace, for the session: "open" and
// "not_in_release" change only with an upgrade, so they are kept; "rolling_out" is read
// again by the next menu that asks.
const placements = new Map<string, Placement>();
const placementKey = (org: string, namespace: string) => `${org}\u0000${namespace}`;

/** Keep the `placement` of a `listLegalHolds` answer for the namespaces it read. */
export function rememberPlacement(org: string, namespaces: readonly string[], placement: Placement): void {
  for (const ns of namespaces) placements.set(placementKey(org, ns), placement);
}

/** Forget every kept placement (tests). */
export function forgetPlacements(): void {
  placements.clear();
}

/**
 * Whether a namespace admin can place a hold here, and `ask`, which reads it: the
 * session's first `listLegalHolds` answer for the namespace (Holds and erasures', the
 * Library's read of its held rows' holds, or one read the first time an admin opens a
 * document or source menu). Read again by the next `ask` while "rolling_out". Null until
 * known, for anyone else, and when the read fails, so a menu never offers what it cannot
 * check.
 */
export function usePlacement(
  scope: { org: string; namespace: string },
  enabled: boolean,
): { placement: Placement | null; ask: () => void } {
  const { org, namespace } = scope;
  const key = placementKey(org, namespace);
  const [read, setRead] = useState<{ key: string; placement: Placement } | null>(null);
  const asking = useRef(false);
  const mounted = useMounted();
  const ask = useCallback(() => {
    if (!enabled || asking.current) return;
    const kept = placements.get(key);
    if (kept && kept !== "rolling_out") {
      setRead({ key, placement: kept });
      return;
    }
    asking.current = true;
    listLegalHolds({ org, namespace }, { limit: 1 })
      .then((r) => {
        rememberPlacement(org, [namespace], r.placement);
        if (mounted.current) setRead({ key, placement: r.placement });
      })
      .catch(() => {
        /* unknown: the menus offer no placement */
      })
      .finally(() => {
        asking.current = false;
      });
  }, [enabled, key, org, namespace, mounted]);
  const placement = read?.key === key ? read.placement : (placements.get(key) ?? null);
  return { placement: enabled ? placement : null, ask };
}

/** Whether the menus offer **Place legal hold…**: not before the placement is known, and
 *  never on a release that places none. */
export function canPlace(placement: Placement | null): boolean {
  return placement === "open" || placement === "rolling_out";
}

/** A row menu's **Place legal hold…**, for a namespace admin once placement is known to be
 *  possible; none otherwise. */
export function placeHoldItems(
  admin: boolean,
  placement: Placement | null,
  onSelect: () => void,
): { label: string; icon: "lock"; onSelect: () => void }[] {
  return admin && canPlace(placement) ? [{ label: "Place legal hold…", icon: "lock", onSelect }] : [];
}

/** A held row's **Open legal hold** items, one per hold of `ids` (in number order): a
 *  badge in a row takes no tab stop, so a keyboard opens the holds from the menu. */
export function openHoldItems(
  ids: readonly string[],
  open: (id: string) => void,
): { label: string; icon: "lock"; onSelect: () => void }[] {
  return ids.map((id) => ({
    label: ids.length === 1 ? "Open legal hold" : `Open legal hold ${id}`,
    icon: "lock",
    onSelect: () => open(id),
  }));
}

/** Each held row's holds, by `<namespace>/<hold id>`: one `listLegalHolds` over the
 *  distinct namespaces of the rows that are on hold (at most 50), read once per set. */
export function useHoldFacts(org: string, namespaces: readonly string[]): ReadonlyMap<string, LegalHold> {
  const wanted = [...new Set(namespaces)].sort().slice(0, 50);
  const key = wanted.join("\u0000");
  const [facts, setFacts] = useState<ReadonlyMap<string, LegalHold>>(new Map());
  useAbortableEffect(
    (signal, live) => {
      if (!wanted.length) return;
      // The holds of the namespace a request names: the first one carries the scope.
      listLegalHolds({ org, namespace: wanted[0] }, { namespaces: wanted, limit: 200 }, { signal })
        .then((r) => {
          rememberPlacement(org, wanted, r.placement);
          if (live()) setFacts(new Map(r.holds.map((h) => [`${h.namespace}/${h.hold_id}`, h])));
        })
        .catch(() => {
          /* the badges keep their ids; only the tooltip's facts are missing */
        });
    },
    [org, key],
  );
  return facts;
}

/** A target kind in the dashboard's words. */
export const TARGET_KIND_LABEL: Record<HoldTargetKind, string> = {
  source: "Source",
  repository: "Repository documents",
  document: "Document",
};

/** What a mirrored source target covers: the hold keeps its copies in the namespace's
 *  mirror, which no count of the hold reaches. `loom holds` says the same. */
export const MIRROR_KEPT = "Copies in the mirror are kept (not counted)";

/** Per source kind, the credential modes in which the sync writes a mirrored source into
 *  the namespace's mirror, as the server's `mirror_synced` reads them; a hold may name
 *  such a source. Kept equal to the server by tests/unit/test_hold_cause_words.py. */
export const MIRROR_SYNCED_MODES: Record<string, readonly string[]> = {
  gdrive: ["shared", "connected", "crawl"],
  linear: ["connected"],
  notion: ["connected"],
};

// The server's `hold_causes` literals and the SDK's, kept equal by
// tests/unit/test_hold_cause_words.py, which parses these literals.
export const CAUSE_WORDS: Record<string, string> = {
  retention: "retention passed",
  store_deleted: "deleted at {store}",
  rule: "matched an exclusion rule",
  channel_change: "channel changed",
  optout: "opted out",
  erasure: "erased",
  attribution_opt_out: "attribution opt-out",
  held_purge: "held value purged",
  credential_revoked: "credential revoked",
  source_removed: "source removed",
  source_retired: "source retired",
  store_retired: "gone from {store}",
  copy_expired: "copy expired",
};
export const STORE_NAMES: Record<string, string> = {
  recording: "Zoom",
  slack: "Slack",
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};
export const CAUSE_BY: Record<string, string> = {
  retention: "by the source's retention",
  store_deleted: "after deletion at {store}",
  rule: "by an exclusion rule",
  channel_change: "after a Slack channel change",
  optout: "by the opt-out reaction",
  erasure: "by an erasure",
  attribution_opt_out: "for the attribution opt-out",
  held_purge: "by the purge of a held value",
  credential_revoked: "after its credential was revoked",
  source_removed: "with its source",
};
/** The causes whose released documents stay restorable for 89 days. */
export const RESTORE_WINDOW_CAUSES: readonly string[] = ["source_retired", "store_retired"];

const store = (kind: string) => STORE_NAMES[kind] ?? "the source";

/** The words for `cause`: an unknown cause reads as itself. */
export function causeWords(cause: string, kind = ""): string {
  return (CAUSE_WORDS[cause] ?? cause).replace("{store}", store(kind));
}

/** What follows "deleted for good": an unknown cause reads "for privacy". */
export function causeBy(cause: string, kind = ""): string {
  return (CAUSE_BY[cause] ?? "for privacy").replace("{store}", store(kind));
}

const plural = (n: number, noun: string) => `${n.toLocaleString()} ${noun}${n === 1 ? "" : "s"}`;

/** The warning of what a hold keeps that its source's retention or an exclusion rule
 *  would delete: "3 of these documents are past their source's retention and 1 matches an
 *  exclusion rule. The hold keeps them until it is released; then they are deleted."; a
 *  clause at 0 left out; '' when both are 0 or unread. `loom holds` says the same
 *  (`cli_holds.conflicts_lines`). */
export function conflictsLine(hold: Pick<LegalHold, "conflicts" | "documents">): string {
  const past = Math.max(hold.conflicts?.past_retention ?? 0, 0);
  const ruled = Math.max(hold.conflicts?.rule_matched ?? 0, 0);
  const clauses = (
    [
      [past, "is past its source's retention", "are past their source's retention"],
      [ruled, "matches an exclusion rule", "match an exclusion rule"],
    ] as const
  )
    .filter(([n]) => n > 0)
    .map(([n, one, many]) => ({ n, words: n === 1 ? one : many }));
  if (clauses.length === 0) return "";
  if (hold.documents === 1)
    return `This document ${clauses.map((c) => c.words).join(" and ")}. The hold keeps it until it is released; then it is deleted.`;
  const [first, ...rest] = clauses;
  const lead = `${first.n.toLocaleString()} of these documents ${first.words}${rest
    .map((c) => ` and ${c.n.toLocaleString()} ${c.words}`)
    .join("")}`;
  return past + ruled === 1
    ? `${lead}. The hold keeps it until it is released; then it is deleted.`
    : `${lead}. The hold keeps them until it is released; then they are deleted.`;
}

/** Deletions waiting on legal holds: their total and `retention passed 2, deleted at the
 *  source 1`, the causes at 0 left out. A hold counts across source kinds, so `{store}`
 *  reads "the source"; a surface that shows one source passes its `kind`. */
export function waitingDeletions(
  counts: Record<string, number> | null | undefined,
  kind = "",
): { total: number; byCause: string } {
  const entries = Object.entries(counts ?? {}).filter(([, n]) => n > 0);
  return {
    total: entries.reduce((a, [, n]) => a + n, 0),
    byCause: entries.map(([cause, n]) => `${causeWords(cause, kind)} ${n.toLocaleString()}`).join(", "),
  };
}

/** Nothing waits on the change: it needs no confirmation. */
export function nothingRuns(w: WouldRun): boolean {
  return Object.keys(w.deferred_deletions ?? {}).length === 0 && (w.erasures ?? []).length === 0;
}

/** "H-9 still preserves 2 of them" (several: "H-9 still preserves 2 and H-12 1"); '' with
 *  no other hold. */
function keptClause(w: WouldRun): string {
  const kept = w.let_go_kept ?? [];
  if (!kept.length) return "";
  const [first, ...rest] = kept;
  const more = rest.map((k) => ` and ${k.hold_id} ${k.documents.toLocaleString()}`).join("");
  return `; ${first.hold_id} still preserves ${first.documents.toLocaleString()}${rest.length ? more : " of them"}`;
}

/** The first sentence of a release or a removal: what it stops preserving. */
export function letGoSentence(w: WouldRun, holdId: string): string {
  const n = w.documents_let_go ?? 0;
  return `Its ${plural(n, "document")} ${n === 1 ? "is" : "are"} no longer preserved by ${holdId}${keptClause(w)}.`;
}

/** What a change lets run, one sentence each; with nothing waiting, the one sentence that
 *  says so. */
export function runSentences(w: WouldRun, removal: boolean): string[] {
  if (nothingRuns(w)) {
    return [
      removal
        ? "Nothing waits on them; they can be deleted and moved again."
        : "Nothing waits on it; its documents can be deleted and moved again.",
    ];
  }
  const out: string[] = [];
  const counts = w.deferred_deletions ?? {};
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  if (total) {
    const causes = Object.entries(counts)
      .map(([cause, n]) => `${causeWords(cause)}: ${n.toLocaleString()}`)
      .join("; ");
    out.push(`${plural(total, "document")} ${total === 1 ? "waits" : "wait"} to be deleted (${causes}).`);
    const restorable = RESTORE_WINDOW_CAUSES.reduce((a, c) => a + (counts[c] ?? 0), 0);
    if (restorable)
      out.push(
        `${restorable.toLocaleString()} of them can be restored for 89 days; the other ${(total - restorable).toLocaleString()} are deleted for good.`,
      );
  }
  const still = (w.still_held ?? []).reduce((a, s) => a + s.documents, 0);
  if (still)
    out.push(`${still.toLocaleString()} more stay under ${(w.still_held ?? []).map((s) => s.hold_id).join(", ")}.`);
  if (w.decisions_deleted || w.decisions_retired || w.decisions_kept) {
    out.push(
      `Of the decisions mined only from them, ${w.decisions_deleted} will be deleted, ${w.decisions_retired} retired (a restore within 14 days brings those back) and ${w.decisions_kept} kept${w.truncated ? " (counted over the first 1,000 documents)" : ""}.`,
    );
  }
  for (const e of w.erasures ?? []) {
    out.push(`Release also finishes erasure ${e.reference || e.erasure_id} for ${plural(e.documents, "document")}.`);
  }
  out.push("This takes effect at once; the deletions start within 15 minutes and can't be undone.");
  return out;
}

export type HoldAction = "delete" | "move" | "edit";

/** What the page says of a call a legal hold refused, or that could not check the holds;
 *  null for any other failure. */
export interface HoldRefusal {
  text: string;
  /** The lowest hold the refusal names, for **Open the hold** (admins only). */
  holdId: string | null;
  /** Every held address of the call. */
  held: string[];
  /** What the refused call moved anyway: a move refused under one document's claims, by a
   *  hold placed or the holds unread while it ran, moves its other documents. */
  moved: string[];
}

const DONE: Record<HoldAction, string> = { delete: "deleted", move: "moved", edit: "saved" };

const strings = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : []);

/** `total`, the documents the page sent; `namespace`, the one they are in. */
export function holdErrorCopy(err: unknown, action: HoldAction, total = 1, namespace?: string): HoldRefusal | null {
  if (!(err instanceof ApiError)) return null;
  if (err.code !== "HOLDS_UNREADABLE" && err.code !== "LEGAL_HOLD") return null;
  // A refusal under one document's claims names what the call moved, and its words say so.
  const underClaims = Array.isArray(err.detail.moved);
  const moved = strings(err.detail.moved);
  if (err.code === "HOLDS_UNREADABLE") {
    const text = underClaims
      ? err.serverMessage
      : `Loom couldn't check legal holds, so nothing was ${DONE[action]}. Try again in a minute.`;
    return { text, holdId: null, held: [], moved };
  }
  const ids = strings(err.detail.hold_ids);
  const held = strings(err.detail.held);
  const count = typeof err.detail.held_count === "number" ? err.detail.held_count : held.length;
  // Documents of another namespace (a move's copy over a held deleted document where it
  // goes): the server's words name it, and its hold ids are that namespace's, so no link.
  const elsewhere = namespace !== undefined && err.detail.namespace !== namespace;
  if (total <= 1 || underClaims || elsewhere) {
    return { text: err.serverMessage, holdId: elsewhere ? null : (ids[0] ?? null), held, moved };
  }
  const verb = action === "move" ? "moved" : "deleted";
  const all = count >= total;
  const lead = all
    ? `All ${plural(total, "document")} are preserved by a namespace admin`
    : `Nothing was ${verb}: ${count.toLocaleString()} of ${total.toLocaleString()} documents ${count === 1 ? "is" : "are"} preserved by a namespace admin`;
  return { text: `${lead}${ids.length ? ` (${ids.join(", ")})` : ""}.`, holdId: ids[0] ?? null, held, moved };
}

/** A refusal toast's **Open the hold**, for the namespace admin its hold ids are answered
 *  to; none for anyone else. `namespace`: the one the refused call wrote in. */
export function openHoldAction(held: HoldRefusal, namespace: string): ToastAction | undefined {
  const holdId = held.holdId;
  if (!holdId) return undefined;
  return {
    label: "Open the hold",
    run: () => useStore.getState().navigate("admin:legal_holds", holdLink({ hold_id: holdId, namespace })),
  };
}
