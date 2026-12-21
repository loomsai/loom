/**
 * A repository's possibly stale sections, grouped by the commit that changed their code: the
 * stale list of `knowledge.list` with `repo`, in every namespace the caller reads, oldest
 * mark first. A listed document's marks of other repositories are left out. A commit's group
 * offers Still accurate for every moved section of it, and Confirm all back to anchored text
 * for the sections whose code came back; each confirms the sections with that commit as the
 * one read, in the documents the caller may write. A code mark served with no commit (as one
 * whose change the caller cannot read is) is listed under no commit, with the server's note
 * of who can check it. Decision marks follow the commits in their own group, each document
 * with its note, its parts as the callout lists them and its own Still accurate, since a
 * confirm names the decision versions one person read; built-from marks come last. Neither
 * group offers a group action. A confirm or a Retry reads the list again and hands the focus
 * to the section's heading.
 */
import { useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { type KnowledgeEntry, listKnowledge, type MarkOut } from "../api";
import { DecisionPartList, DecisionStillAccurate } from "../components/docs/DecisionPartList";
import { type GroupItem, GroupConfirmDialog, writableItems } from "../components/docs/GroupConfirmDialog";
import { sectionName } from "../components/docs/MarkCallout";
import { StillAccurateDialog } from "../components/docs/StillAccurateDialog";
import { Loading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListTime } from "../components/ui/ListTime";
import { SectionHeading } from "../components/ui/SectionHeading";
import { docsText, shortCommit } from "../lib/docsText";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { notApplied, notSupportedLine, refusedField } from "../lib/notApplied";
import { markTone, trustLabel, trustOf } from "../lib/trust";

const PAGE = 50;
/** The fields the stale list sends this release adds: a server that ignores one lists more. */
const SENT = ["stale", "repo"];

/** The code marks of one commit (`commit` "" for those served with none), the decision
 *  marks, or the built-from marks. */
export interface CommitGroup {
  kind: "commit" | "decision" | "source";
  commit: string;
  author: string;
  changedAt: string;
  items: GroupItem[];
}

/** A group's key; the decision and built-from groups' never equal a commit's. */
const groupKey = (g: Pick<CommitGroup, "kind" | "commit">) => (g.kind === "commit" ? `commit:${g.commit}` : g.kind);

/** The rows' code marks of repository `repoId` by the commit that last changed them, in the
 *  order listed, then the decision marks, whatever repositories a mark names (a decision part
 *  names none), and the built-from marks last. A row's marks are its document's, whatever
 *  repository they name. */
export function groupByCommit(org: string, repoId: string, rows: readonly KnowledgeEntry[]): CommitGroup[] {
  const groups = new Map<string, CommitGroup>();
  for (const row of rows)
    for (const mark of row.marks ?? []) {
      const kind = mark.cause === "code" ? "commit" : mark.cause;
      if (kind === "commit" && !mark.repos?.includes(repoId)) continue;
      const commit = kind === "commit" ? (mark.latest_commit ?? "") : "";
      const key = groupKey({ kind, commit });
      const group = groups.get(key) ?? {
        kind,
        commit,
        author: mark.latest_commit_author ?? "",
        changedAt: mark.changed_at,
        items: [],
      };
      group.items.push({
        org,
        namespace: row.namespace ?? "",
        sourceUri: row.source_uri,
        title: row.title || row.source_uri,
        mark,
      });
      groups.set(key, group);
    }
  const all = [...groups.values()];
  return (["commit", "decision", "source"] as const).flatMap((kind) => all.filter((g) => g.kind === kind));
}

/** A group action: the items it confirms and its words. */
interface Action {
  title: string;
  items: GroupItem[];
}

/** A commit's group actions; the back count counts the sections the caller may confirm.
 *  A group with no commit has none: a confirm sends the commit read. */
function groupActions(group: CommitGroup, writerReason: (namespace: string) => string | null): Action[] {
  if (!group.commit) return [];
  const of = (trust: MarkOut["trust"]) => group.items.filter((it) => trustOf(it.mark) === trust);
  const moved = of("code_moved");
  const back = of("back");
  const n = String(writableItems(back, writerReason).length);
  return [
    ...(moved.length ? [{ title: docsText("ui.repo.confirm_commit"), items: moved }] : []),
    ...(back.length ? [{ title: docsText("ui.callout.confirm_back", { n }), items: back }] : []),
  ];
}

/** One document of the decision group: its note, its parts as the callout lists them (`id`
 *  names the parts list, unique on the page) and its own Still accurate. */
function DecisionItem({
  it,
  id,
  writerReason,
  onStill,
  onRetry,
}: {
  it: GroupItem;
  id: string;
  writerReason: (namespace: string) => string | null;
  onStill: (it: GroupItem) => void;
  onRetry: () => void;
}) {
  return (
    <li className="space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={trustLabel(it.mark)} state={markTone(it.mark)} size="sm" />
        <span className="text-text-muted">{it.title}</span>
        <span>{sectionName(it.mark)}</span>
      </div>
      {it.mark.note && <p className="m-0">{it.mark.note}</p>}
      <DecisionPartList mark={it.mark} id={id} onRetry={onRetry} />
      <DecisionStillAccurate
        mark={it.mark}
        org={it.org}
        writeReason={writerReason(it.namespace)}
        onConfirm={() => onStill(it)}
        onRetry={onRetry}
      />
    </li>
  );
}

const GROUP_TITLE = { decision: "ui.repo.decision_group", source: "ui.repo.source_group" } as const;

function Group({
  group,
  idPrefix,
  writerReason,
  onAction,
  onStill,
  onRetry,
}: {
  group: CommitGroup;
  idPrefix: string;
  writerReason: (namespace: string) => string | null;
  onAction: (action: Action) => void;
  onStill: (it: GroupItem) => void;
  onRetry: () => void;
}) {
  return (
    <li className="space-y-1 border-b border-border py-2 last:border-b-0">
      <p className="m-0 flex flex-wrap items-center gap-x-2 text-xs">
        {group.kind !== "commit" ? (
          <span className="font-semibold">{docsText(GROUP_TITLE[group.kind])}</span>
        ) : (
          <>
            <span className={group.commit ? "font-mono font-semibold" : "font-semibold"}>
              {group.commit
                ? docsText("ui.callout.commit", { c: shortCommit(group.commit) })
                : docsText("ui.repo.no_commit_group")}
            </span>
            {group.author && <span>{docsText("ui.callout.by", { author: group.author })}</span>}
            <ListTime time={group.changedAt} />
          </>
        )}
      </p>
      <ul className="m-0 list-none space-y-1 p-0 text-xs">
        {group.items.map((it, n) =>
          group.kind === "decision" ? (
            <DecisionItem
              key={`${it.namespace}\n${it.sourceUri}\n${it.mark.mark_id}`}
              it={it}
              id={`${idPrefix}-decisions-${n}`}
              writerReason={writerReason}
              onStill={onStill}
              onRetry={onRetry}
            />
          ) : (
            <li
              key={`${it.namespace}\n${it.sourceUri}\n${it.mark.mark_id}`}
              className="flex flex-wrap items-center gap-2"
            >
              <Badge text={trustLabel(it.mark)} state={markTone(it.mark)} size="sm" />
              <span className="text-text-muted">{it.title}</span>
              <span>{sectionName(it.mark)}</span>
              {!it.mark.change_readable && it.mark.cannot_check_note && (
                <span className="text-text-muted">{it.mark.cannot_check_note}</span>
              )}
            </li>
          ),
        )}
      </ul>
      {groupActions(group, writerReason).map((action) => {
        // With no document the caller may write, the action stays in view with why.
        const reasons = action.items.map((it) => writerReason(it.namespace));
        const locked = reasons.every(Boolean) ? reasons[0] : null;
        return (
          <Unavailable key={action.title} reason={locked}>
            <Button type="secondary" htmlType="button" onClick={() => onAction(action)}>
              {action.title}
            </Button>
          </Unavailable>
        );
      })}
    </li>
  );
}

type Read =
  | { kind: "loading" }
  | { kind: "ready"; rows: KnowledgeEntry[]; cursor: string | null }
  | { kind: "not_supported"; field: string }
  | { kind: "error"; message: string };

/** `writerReason`: why the caller may not write a section's namespace, null where it may (on
 *  the repository's trunk, the maintainer it needs). */
export function RepoStaleByCommit({
  org,
  namespace,
  repoId,
  writerReason,
}: {
  org: string;
  namespace: string;
  repoId: string;
  writerReason: (namespace: string) => string | null;
}) {
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [more, setMore] = useState(false);
  const [nonce, setNonce] = useState(0);
  const [action, setAction] = useState<Action | null>(null);
  // The decision item whose Still accurate dialog is open.
  const [still, setStill] = useState<GroupItem | null>(null);
  const headingId = useId();
  // Set when a dialog closes into a read of the list again, which unmounts its opener: the
  // dialog's close then hands the focus to the heading.
  const toHeading = useRef(false);
  const focusHeading = () => document.getElementById(headingId)?.focus();
  // A read again shows Loading, which unmounts every item: the focus moves to the heading
  // before Retry goes, whatever the read answers.
  const reread = () => {
    focusHeading();
    setNonce((n) => n + 1);
  };
  // After a confirm, and after any close of the dialog on a decision that changed again: the
  // list is read again, so no dialog sends a mark older than the list shows.
  const afterDialog = () => {
    toHeading.current = true;
    setStill(null);
    setNonce((n) => n + 1);
  };
  const page = (cursor: string | undefined, signal?: AbortSignal) =>
    listKnowledge({ org, namespace }, { stale: true, repo: repoId, order: "stale_since", limit: PAGE, cursor, signal });

  useAbortableEffect(
    async (signal, live) => {
      setRead({ kind: "loading" });
      try {
        const answer = await page(undefined, signal);
        if (!live()) return;
        const ignored = notApplied(answer, SENT);
        setRead(
          ignored.length
            ? { kind: "not_supported", field: ignored[0] }
            : { kind: "ready", rows: answer.rows, cursor: answer.next_cursor },
        );
      } catch (e) {
        if (!live()) return;
        const field = refusedField(e, ["order"]);
        setRead(field ? { kind: "not_supported", field } : { kind: "error", message: errorLine(e) });
      }
    },
    [org, namespace, repoId, nonce],
  );

  const loadMore = async () => {
    if (read.kind !== "ready" || !read.cursor) return;
    setMore(true);
    try {
      const answer = await page(read.cursor);
      // A replica a release behind answered this page without the filter: it lists more.
      const ignored = notApplied(answer, SENT);
      setRead(
        ignored.length
          ? { kind: "not_supported", field: ignored[0] }
          : { kind: "ready", rows: [...read.rows, ...answer.rows], cursor: answer.next_cursor },
      );
    } catch (e) {
      setRead({ kind: "error", message: errorLine(e) });
    } finally {
      setMore(false);
    }
  };

  const groups = read.kind === "ready" ? groupByCommit(org, repoId, read.rows) : [];
  return (
    <section aria-labelledby={headingId} className="space-y-1">
      <SectionHeading id={headingId} level={3} focusable label={docsText("ui.repo.stale_title")} />
      {read.kind === "loading" && <Loading label={docsText("ui.repo.stale_title")} className="h-8" />}
      {read.kind === "not_supported" && <p className="m-0 text-xs text-text-muted">{notSupportedLine(read.field)}</p>}
      {read.kind === "error" && (
        <p className="m-0 text-xs text-text-muted" role="status">
          {read.message}
        </p>
      )}
      {read.kind === "ready" && groups.length === 0 && (
        <p className="m-0 text-xs text-text-muted">{docsText("ui.repo.none_stale")}</p>
      )}
      {groups.length > 0 && (
        <ul className="m-0 list-none p-0">
          {groups.map((g) => (
            <Group
              key={groupKey(g)}
              group={g}
              idPrefix={headingId}
              writerReason={writerReason}
              onAction={setAction}
              onStill={setStill}
              onRetry={reread}
            />
          ))}
        </ul>
      )}
      {read.kind === "ready" && read.cursor && (
        <BusyButton type="secondary" htmlType="button" busy={more} onClick={loadMore}>
          {docsText("ui.dialog.load_more")}
        </BusyButton>
      )}
      {action && (
        <GroupConfirmDialog
          open
          onOpenChange={(open) => !open && setAction(null)}
          title={action.title}
          items={action.items}
          writerReason={writerReason}
          onDone={() => setNonce((n) => n + 1)}
        />
      )}
      {still && (
        <StillAccurateDialog
          open
          onOpenChange={(open) => !open && setStill(null)}
          // The list read no revision: the confirm goes unguarded, as a group confirm's do.
          target={{ org: still.org, namespace: still.namespace, sourceUri: still.sourceUri }}
          mark={still.mark}
          mode="confirm"
          onConfirmed={afterDialog}
          onReload={afterDialog}
          onCloseAutoFocus={(e) => {
            if (!toHeading.current) return;
            toHeading.current = false;
            e.preventDefault();
            focusHeading();
          }}
        />
      )}
    </section>
  );
}
