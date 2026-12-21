import { useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Title } from "@clickhouse/click-ui/Title";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemoryById, type MemoryDetail } from "../api";
import { restoreRow, setAside, type KindState } from "../api/kinds";
import { linkEdge, type LinkResult, type RowRef, type UpstreamChange } from "../api/upstream";
import { errorLine } from "../lib/errorWords";
import {
  asideConfirm,
  excerptPending,
  isKind,
  kindLabel,
  noteLine,
  pursuit,
  restoreConfirm,
  useExcerpts,
} from "../lib/kinds";
import * as U from "../lib/upstream";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";
import { Unavailable } from "./ui";
import { UpstreamCompare } from "./UpstreamCompare";

type Scope = { org: string; namespace: string };
/** A row the drawer opens: its key and writer, with the versions History opens ticked. */
export type OpenRow = (
  r: Pick<RowRef, "key" | "agent" | "user_id" | "session_id">,
  versions?: [string, string],
) => void;

/** The row's open upstream changes: what memory.get served, less what a settle here cleared. */
export function useUpstreamNow(detail: MemoryDetail | null): UpstreamChange[] {
  U.useSettleMemory();
  const id = detail?.memory_id;
  return id ? (detail.upstream_changes ?? []).filter((c) => !U.settledHere(id, c)) : [];
}

/** The read could not check what the row rests on. */
export const upstreamUnknown = (detail: MemoryDetail | null) =>
  (detail?.degraded ?? []).some((n) => n.includes("upstream_unavailable"));

const edgeId = (c: UpstreamChange) => JSON.stringify([c.key, c.relation]);

/** The upstreams replaced at another key, one per edge, each ticked by default to re-point
 *  before a whole-row settle (Still true, an edit), and their checkboxes. */
export function useRepoints(memoryId: string | undefined, changes: UpstreamChange[]) {
  const [off, setOff] = useState<{ memoryId?: string; ids: string[] }>({ ids: [] });
  const unticked = off.memoryId === memoryId ? off.ids : [];
  const replaced = changes.filter(
    (c): c is UpstreamChange & { successor: RowRef } => !!c.keep_call && U.replacedElsewhere(c),
  );
  const ticked = replaced.filter((c) => !unticked.includes(edgeId(c)));
  const boxes =
    replaced.length === 0 ? null : (
      <div className="space-y-1">
        {replaced.map((c) => {
          const on = !unticked.includes(edgeId(c));
          return (
            <div key={edgeId(c)} className="[overflow-wrap:anywhere]">
              <Checkbox
                label={U.repointBox(c.successor.key, c.key, c.also_settles_other_writers)}
                checked={on}
                onCheckedChange={(v) =>
                  setOff({
                    memoryId,
                    ids: v === true ? unticked.filter((i) => i !== edgeId(c)) : [...unticked, edgeId(c)],
                  })
                }
              />
              {!on && <p className="m-0 text-xs text-text-muted">{U.stopsWatching(c.key)}</p>}
            </div>
          );
        })}
      </div>
    );
  return { ticked, boxes };
}

/** Re-point each ticked edge of the row at `fromKey` before a whole-row settle. The keys it
 *  rests on now, or null when one was refused: the toast names the refusal and the edges
 *  that moved anyway, and the settle then writes nothing. */
export async function repointFirst(scope: Scope, fromKey: string, ticked: UpstreamChange[]): Promise<string[] | null> {
  if (ticked.length === 0) return [];
  const outcomes = await U.runSettles(
    ticked.map((c) => U.callFor("repoint", c, fromKey, scope.namespace)),
    (call) => linkEdge(scope.org, call),
    () => {},
  );
  const moved = outcomes.flatMap((o) => ("result" in o && o.result.repointed_to ? [o.result.repointed_to] : []));
  const refused = outcomes.find((o) => "error" in o);
  if (refused && "error" in refused) {
    toast(U.refusedAfter(moved, U.refusalLine(refused.error, refused.call.to_key)), "error");
    return null;
  }
  return moved;
}

/** What a re-point answered beyond the settle (`repointLine`, `behindLine`) for the edge
 *  from `from`, and the other rows that replaced the upstream (`kept_old_edge`). */
export type Notice = { from: string; line: string; also: string[]; change: UpstreamChange };

/** The other rows that replaced an upstream, from a re-point's answer. */
export const otherSuccessors = (r: LinkResult) =>
  r.kept_old_edge?.reason === "other_successors" ? r.kept_old_edge.other_successors : [];

/** A re-point's notice: its words (`children`), then one Rest on X too for each other row
 *  that replaced the upstream, which sends the same re-point to that row. `onRested` runs
 *  after each one the server answers. */
export function RepointNotice({
  scope,
  notice,
  linkReason,
  onRested,
  children,
}: {
  scope: Scope;
  notice: Notice;
  linkReason: string | null;
  onRested?: () => void;
  children: ReactNode;
}) {
  // The rows rested on from this notice; a new notice starts with none.
  const [rested, setRested] = useState<{ notice: Notice | null; keys: string[] }>({ notice: null, keys: [] });
  const done = rested.notice === notice ? rested.keys : [];
  const also = notice.also.filter((s) => !done.includes(s));
  const [busy, setBusy] = useState(false);
  // A Rest on X too that answers leaves while focused: focus goes to the button now in its
  // place, else the last one, else the notice's words.
  const box = useRef<HTMLDivElement>(null);
  const words = useRef<HTMLSpanElement>(null);
  const focusAt = useRef<number | null>(null);
  useEffect(() => {
    const at = focusAt.current;
    if (at === null || busy) return;
    focusAt.current = null;
    const buttons = box.current?.querySelectorAll("button") ?? [];
    (buttons[Math.min(at, buttons.length - 1)] ?? words.current)?.focus();
  });
  const restOnToo = async (to: string) => {
    if (busy || linkReason) return;
    setBusy(true);
    try {
      const r = await linkEdge(scope.org, U.alsoRestOnCall(notice.change, to, notice.from, scope.namespace));
      U.rememberSettled(r.notes_settled, { namespace: scope.namespace, fromKey: notice.from });
      onRested?.();
      // A server a release behind ran a plain link to the upstream: the row does not rest on
      // `to`, so its button stays.
      const behind = U.behindLine(r, notice.change.key);
      if (behind) {
        toast(behind, "error");
        return;
      }
      focusAt.current = also.indexOf(to);
      setRested((prev) => ({ notice, keys: [...(prev.notice === notice ? prev.keys : []), to] }));
      toast(U.nowRestsOn([to]), "ok");
    } catch (e) {
      toast(U.refusalLine(e, notice.change.key), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div ref={box} className="flex flex-wrap items-center gap-2 text-sm [overflow-wrap:anywhere]">
      <span ref={words} tabIndex={-1}>
        {children}
      </span>
      {also.map((to) => (
        <Unavailable key={to} reason={linkReason} tip={to}>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void restOnToo(to)}>
            {U.restOnToo(to)}
          </Button>
        </Unavailable>
      ))}
    </div>
  );
}

/** The note under a refuted, set-aside or reinstated upstream, once its excerpt is read. */
export function NoteLine({ change, excerpt }: { change: UpstreamChange; excerpt: string | null }) {
  const line = noteLine(change, excerpt);
  return line ? <p className="m-0 text-sm [overflow-wrap:anywhere]">{line}</p> : null;
}

/**
 * The memory drawer's Upstream changes section: one line per changed upstream the row rests
 * on, with Open upstream and Compare, then per edge (under its newest line) the settles of
 * that edge alone, and Set this aside too on a row of the four kinds that is pursued, or
 * Keep set aside and Restore under the premise of a row set aside for it that holds again;
 * then the re-point checkboxes and Still true, which settles them all. `readOnly` (a
 * repository's trunk, whose review changes no link) keeps the lines, Open upstream and
 * Compare, and draws no settle.
 */
export function UpstreamChangesSection({
  scope,
  memoryKey,
  row,
  memoryType,
  kindState,
  changes,
  unknown,
  linkReason,
  asideReason = null,
  repointBoxes,
  stillTrue,
  readOnly,
  onOpen,
  onSettled,
  onStateChanged,
}: {
  scope: Scope;
  memoryKey: string;
  row: { memory_id: string; agent: string; user_id: string; session_id: string };
  memoryType?: string | null;
  kindState?: KindState;
  changes: UpstreamChange[];
  unknown: boolean;
  linkReason: string | null;
  /** Why the caller cannot set the row aside or restore it (memory.set_aside), or null. */
  asideReason?: string | null;
  repointBoxes: ReactNode;
  stillTrue: ReactNode;
  readOnly: boolean;
  onOpen: OpenRow;
  onSettled: () => void;
  /** After a set-aside or a restore here answers: the row's state changed. */
  onStateChanged?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [comparing, setComparing] = useState<string | null>(null);
  // A re-point that left other rows replacing the upstream: kept after the line it settled
  // leaves, so each can be rested on too.
  const [notice, setNotice] = useState<Notice | null>(null);
  const excerpts = useExcerpts(scope.org, changes);
  if (!unknown && changes.length === 0 && !notice) return null;
  // Not on a refuted or set-aside row: it would replace a set-aside's reason, and start no
  // state run on a refuted one.
  const asideable = isKind(memoryType) && pursuit(kindState) === "";

  // Set this aside too (for its premise, with the upstream's key as its note, which the
  // row's set-aside label quotes), or Restore it.
  const changeState = async (kind: U.AsideKind, c: UpstreamChange) => {
    if (busy || asideReason) return;
    if (!(await confirmAction(kind === "aside" ? asideConfirm(memoryKey, 1) : restoreConfirm(memoryKey)))) return;
    setBusy(true);
    try {
      const ref = { ...row, key: memoryKey };
      const r = kind === "aside" ? await setAside(scope, ref, "premise", c.key) : await restoreRow(scope, ref);
      U.rememberSettled(r.notes_settled, { namespace: scope.namespace, fromKey: memoryKey });
      toast(kind === "aside" ? `${memoryKey} ${kindLabel(r.kind_state)}` : `Restored ${memoryKey}`, "ok");
      onStateChanged?.();
    } catch (e) {
      // A 404 is the row, not the link: GONE_LINK would misword it.
      toast(errorLine(e), "error");
    } finally {
      setBusy(false);
    }
  };

  const settle = async (kind: U.LinkKind, c: UpstreamChange) => {
    if (busy || linkReason) return;
    const others = c.also_settles_other_writers;
    if (kind === "remove" || others > 0) {
      const ok = await confirmAction({ ...U.confirmOf(kind, c, 1, U.rowReach(others)), danger: kind === "remove" });
      if (!ok) return;
    }
    setBusy(true);
    const where = { namespace: scope.namespace, fromKey: memoryKey };
    try {
      const r = await linkEdge(scope.org, U.callFor(kind, c, memoryKey, scope.namespace));
      // A server a release behind names no settled rows: this row's note is the one settled.
      U.rememberSettled(
        r.notes_settled ?? [
          { upstream_key: c.key, relation: c.relation, change: c.change, changed_at: c.changed_at, rows: [row] },
        ],
        where,
      );
      const line = U.behindLine(r, c.key) ?? U.repointLine(r, c.key);
      const also = otherSuccessors(r);
      toast(line ?? U.resultLine(kind, 1, 0), "ok");
      setNotice(line && also.length ? { from: memoryKey, line, also, change: c } : null);
    } catch (e) {
      toast(U.refusalLine(e, c.key), "error");
    } finally {
      setBusy(false);
      onSettled();
    }
  };

  const act = (label: string, name: string, kind: U.SettleKind, c: UpstreamChange, tip?: string) =>
    readOnly ? null : (
      <Unavailable reason={U.isAsideKind(kind) ? asideReason : linkReason} tip={tip}>
        <Button
          type="secondary"
          htmlType="button"
          disabled={busy}
          aria-label={name}
          onClick={() => void (U.isAsideKind(kind) ? changeState(kind, c) : settle(kind, c))}
        >
          {label}
        </Button>
      </Unavailable>
    );

  return (
    <section aria-labelledby="upstream-changes" className="space-y-3 rounded-xl border border-border px-4 py-3">
      <Title type="h3" size="sm" id="upstream-changes">
        {U.SECTION}
      </Title>
      {unknown ? (
        <p className="m-0 text-sm text-text-muted">{U.UNKNOWN}</p>
      ) : (
        <>
          <ul className="m-0 list-none space-y-3 p-0">
            {changes.map((c) => {
              const id = JSON.stringify([c.key, c.relation, c.changed_at, c.memory_id]);
              return (
                <li key={id} aria-busy={excerptPending(c, excerpts) || undefined} className="space-y-2">
                  {/* Rests on… focuses the line of a flagged key it already rests on. */}
                  <p tabIndex={-1} data-upstream-line={c.key} className="m-0 text-sm break-all">
                    {c.key}
                    {U.changePhrase(c)}
                    {c.successor && c.change !== "revised" && (
                      <>
                        {U.REPLACED_BY}
                        <Link
                          component="button"
                          type="button"
                          size="sm"
                          onClick={() => c.successor && onOpen(c.successor)}
                        >
                          {c.successor.key}
                        </Link>
                      </>
                    )}
                  </p>
                  {excerpts.has(c.memory_id) && <NoteLine change={c} excerpt={excerpts.get(c.memory_id) ?? null} />}
                  {c.change === "expired" && <p className="m-0 text-sm">{U.expiredLine(c)}</p>}
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="secondary"
                      htmlType="button"
                      aria-label={U.lineNames.openUpstream(c.key)}
                      onClick={() =>
                        onOpen(
                          c,
                          c.change === "revised" && c.version_then && c.version_now
                            ? [c.version_then, c.version_now]
                            : undefined,
                        )
                      }
                    >
                      {U.OPEN_UPSTREAM}
                    </Button>
                    {U.comparable(c.change) && (
                      <Button
                        type="secondary"
                        htmlType="button"
                        aria-expanded={comparing === id}
                        aria-label={U.lineNames.compare(c.key)}
                        onClick={() => setComparing((v) => (v === id ? null : id))}
                      >
                        {U.COMPARE}
                      </Button>
                    )}
                    {/* An edge's settles show once, under its newest change, which carries the call. */}
                    {c.keep_call &&
                      (c.change === "reinstated" ? (
                        // The row was set aside for this upstream, which holds again.
                        <>
                          {act(U.KEEP_SET_ASIDE, U.lineNames.keepSetAside(c.key), "keepAside", c)}
                          {act(U.RESTORE, U.lineNames.restore(c.key), "restore", c)}
                        </>
                      ) : (
                        <>
                          {U.replacedElsewhere(c) ? (
                            <>
                              {act(
                                U.restOnInstead(c.successor.key),
                                U.lineNames.restOnInstead(c.successor.key, c.key),
                                "repoint",
                                c,
                                c.successor.key,
                              )}
                              {act(U.keepResting(c.key), U.lineNames.keepResting(c.key), "keep", c, c.key)}
                            </>
                          ) : (
                            act(U.STILL_HOLDS, U.lineNames.stillHolds(c.key), "still", c)
                          )}
                          {(c.change === "retired" || c.change === "expired") &&
                            act(U.noLongerRestsOn(c.key), U.lineNames.noLongerRestsOn(c.key), "remove", c, c.key)}
                          {asideable && act(U.SET_ASIDE_TOO, U.lineNames.setAsideToo(c.key), "aside", c)}
                        </>
                      ))}
                  </div>
                  {comparing === id && (
                    <UpstreamCompare
                      change={c}
                      org={scope.org}
                      namespace={scope.namespace}
                      onOpenSuccessor={() => c.successor && onOpen(c.successor)}
                    />
                  )}
                </li>
              );
            })}
          </ul>
          {notice && (
            <RepointNotice scope={scope} notice={notice} linkReason={linkReason} onRested={onSettled}>
              {notice.line}
            </RepointNotice>
          )}
          {changes.length > 0 && !readOnly && (
            <>
              {repointBoxes}
              <div className="flex flex-wrap items-center gap-2">{stillTrue}</div>
            </>
          )}
        </>
      )}
    </section>
  );
}

/** "Superseded by <key>", the key a link to the row that replaced this one, at this key or
 *  another; `fallback` until that row is read, or when it cannot be. */
export function SupersededBy({
  org,
  memoryId,
  fallback,
  onOpen,
}: {
  org: string;
  memoryId: string;
  fallback: string;
  onOpen: OpenRow;
}) {
  const [row, setRow] = useState<RowRef | null>(null);
  useEffect(() => {
    let live = true;
    setRow(null);
    getMemoryById(org, memoryId, { omit_high_value: true })
      .then((r) => {
        if (live && r.found)
          setRow({
            key: r.memory_key,
            memory_id: memoryId,
            agent: r.agent ?? "",
            user_id: r.user_id ?? "-",
            session_id: r.session_id ?? "-",
          });
      })
      .catch(() => {
        /* the status keeps its words without the link */
      });
    return () => {
      live = false;
    };
  }, [org, memoryId]);
  if (!row) return <>{fallback}</>;
  return (
    <span className="[overflow-wrap:anywhere]">
      {U.SUPERSEDED_BY}
      <Link component="button" type="button" size="sm" onClick={() => onOpen(row)}>
        {row.key}
      </Link>
    </span>
  );
}
