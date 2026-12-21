/** A decision mark's parts as the reader may see them, the words of a part's change, and
 *  when Still accurate is offered: one helper for the callout, the repository card's
 *  decision group and the Still accurate dialog, so none words a kind or offers a confirm
 *  apart. */
import type { DecisionPartOut, PartOut } from "../api/knowledge";
import { docsText } from "./docsText";
import { truncate } from "./format";

/** The change of a readable decision part, as its part line ends: `· superseded by
 *  <D2 scenario>`, `· revised`, … `cut` shortens the successor's scenario (40 in the
 *  callout; the dialog passes none). Called only for `d.readable`: an unreadable or unread
 *  part has no line, and the server serves its `change_kind` as ''. */
export function decisionKindWords(d: DecisionPartOut, cut?: number): string {
  switch (d.change_kind) {
    case "superseded": {
      // An unreadable successor is served as "a decision you cannot read".
      const s = d.successor_scenario ?? "";
      if (!s) return docsText("ui.decision.kind.superseded_none");
      return docsText("ui.decision.kind.superseded", { successor: cut ? truncate(s, cut) : s });
    }
    case "outcome_recorded":
      if (d.worked == null) return docsText("ui.decision.kind.outcome_recorded");
      return docsText(d.worked ? "ui.decision.kind.outcome_worked" : "ui.decision.kind.outcome_failed");
    case "revised":
    case "retired":
    case "expired":
      return docsText(`ui.decision.kind.${d.change_kind}`);
    default:
      return "";
  }
}

/** A decision part the reader may read: its decision is served. */
export type ReadablePart = PartOut & { decision: DecisionPartOut };

const isReadable = (p: PartOut): p is ReadablePart => !!p.decision?.readable;

/** The open parts of a decision mark by what the reader may see of them, in served order:
 *  a part served with no decision counts as one the reader may not read. */
export function decisionParts(parts: readonly PartOut[]): {
  readable: ReadablePart[];
  unreadable: PartOut[];
  unread: PartOut[];
} {
  const out = { readable: [] as ReadablePart[], unreadable: [] as PartOut[], unread: [] as PartOut[] };
  for (const p of parts) {
    if (isReadable(p)) out.readable.push(p);
    else if (p.decision?.unread) out.unread.push(p);
    else out.unreadable.push(p);
  }
  return out;
}

// The version each 409 decision_changed named, by org, namespace and key, for this page
// view (as lib/legalHolds.ts keeps placements). The server checks a confirm against the
// key's version now, while the served version_now is the part's, which the link pass
// writes up to one pass later: a mark read in between still names the old version, and a
// confirm of it is refused again.
const behind = new Map<string, number>();

const versionKey = (org: string, namespace: string, key: string) => JSON.stringify([org, namespace, key]);

/** Keep the `version_now` of a 409 `decision_changed` (its `detail.namespace`, `key`,
 *  `version_now`), raising a kept one only. */
export function rememberDecisionVersion(org: string, namespace: string, key: string, versionNow: number): void {
  const at = versionKey(org, namespace, key);
  behind.set(at, Math.max(behind.get(at) ?? 0, versionNow));
}

/** Forget every kept version (tests). */
export function forgetDecisionVersions(): void {
  behind.clear();
}

/** Still accurate for a decision mark: "offer" when a part is readable (the confirm sends
 *  those parts; not `change_readable`, which is false when any part is unreadable),
 *  "updating" when a part is readable but some readable part's `version_now` is below the
 *  version a 409 named for its decision (the confirm would be refused again), "unread" when
 *  none is readable and some could not be read (so a failed read never looks like a
 *  permission), and "none" when every open part is one the reader may not read. */
export function decisionConfirm(parts: readonly PartOut[], org: string): "offer" | "updating" | "unread" | "none" {
  const { readable, unread } = decisionParts(parts);
  if (readable.length === 0) return unread.length ? "unread" : "none";
  const lags = ({ decision: d }: ReadablePart) =>
    (d.version_now ?? 0) < (behind.get(versionKey(org, d.namespace ?? "", d.key ?? "")) ?? 0);
  return readable.some(lags) ? "updating" : "offer";
}
