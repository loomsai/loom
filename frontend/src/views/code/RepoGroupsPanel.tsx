/**
 * The org's repository groups on the Repositories page, between the repository list and the
 * trackers: each group with its members, where a member the caller cannot read offers Join
 * or Request access through the page's own join dialog, and, for a maintainer of every
 * member, Edit and Delete. It reads the groups on mount, after each write and when the
 * page's `code.repos` rows change what the caller reads or maintains, never on a poll that
 * changes nothing; each member's standing is the page's row for it (lib/repoGroups.ts).
 */
import { lazy, memo, Suspense, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { CodeRepoSummary } from "../../api";
import { deleteRepoGroup, listRepoGroups, MIN_GROUP_MEMBERS, type RepositoryGroup } from "../../api/repoGroups";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { Chip, ListRow, Loading, SectionHeading, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { RowMenu } from "../../components/ui/RowMenu";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import type { JoinRole } from "../../lib/joinActions";
import { isOpAbsent } from "../../lib/opAbsent";
import { changeReason, memberViews, repositories, type MemberView, type ReposByNamespace } from "../../lib/repoGroups";
import { closedHint } from "../../lib/repositoryCard";
import { useStore } from "../../lib/state";
import { type ShowMoreRows, useShowMore } from "../../lib/useShowMore";

// The dialog loads on its first open.
const RepoGroupDialog = lazy(() => import("./RepoGroupDialog").then((m) => ({ default: m.RepoGroupDialog })));

const FIRST_SHOWN = 10;
const HEADING = "repo-groups-heading";

const ROWS: ShowMoreRows<RepositoryGroup> = {
  key: (g) => g.repo_group,
  rows: (list) =>
    [...(list?.querySelectorAll<HTMLElement>("li[data-group]") ?? [])].map((li) => [
      li.dataset.group ?? "",
      // The row menu's trigger, which names the group: a member's Join comes first in the row.
      li.querySelector<HTMLElement>(".list-row-control") ?? li,
    ]),
};

export const RepoGroupsPanel = memo(function RepoGroupsPanel({
  org,
  repos,
  onRequest,
}: {
  org: string;
  /** Every `code.repos` row the caller may see, readable or request-only. */
  repos: CodeRepoSummary[];
  /** Opens the page's join dialog for a branch, as a reader or to maintain it. */
  onRequest: (row: CodeRepoSummary, role: JoinRole) => void;
}) {
  const whoami = useStore((s) => s.whoami);
  const delegated = !!whoami?.delegated;
  const [groups, setGroups] = useState<RepositoryGroup[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  // A read in flight: a re-read keeps the groups on screen, marked busy.
  const [reading, setReading] = useState(false);
  const [reads, setReads] = useState(0);
  // The dialog: a group to edit, or null to create one.
  const [editing, setEditing] = useState<{ group: RepositoryGroup | null } | null>(null);
  const reread = () => setReads((n) => n + 1);
  // What the caller reads and maintains, which a group's `unreadable` and `maintainer` follow:
  // a join, an approval or a grant changes it, and the groups are read again.
  const standing = useMemo(
    () => repos.map((r) => `${r.namespace}:${r.readable !== false}:${r.my_role}`).join(" "),
    [repos],
  );

  useAbortableEffect(
    async (signal, live) => {
      setReading(true);
      try {
        const rows = await listRepoGroups(org, { signal });
        if (!live()) return;
        setGroups(rows);
        setError(null);
      } catch (e) {
        if (live()) setError(e);
      } finally {
        if (live()) setReading(false);
      }
    },
    [org, reads, standing],
  );

  // The read after a delete takes the group's row, and with it the row menu the confirm
  // handed the focus back to: focus that fell to the page goes to the section's heading.
  const deleted = useRef<string | null>(null);
  useLayoutEffect(() => {
    const name = deleted.current;
    if (name === null || groups?.some((g) => g.repo_group === name)) return;
    deleted.current = null;
    if (document.activeElement === document.body) document.getElementById(HEADING)?.focus();
  }, [groups]);

  const byNs = useMemo<ReposByNamespace>(() => new Map(repos.map((r) => [r.namespace, r])), [repos]);
  const taken = useMemo(() => new Set((groups ?? []).map((g) => g.repo_group)), [groups]);
  const { shown, list, moreLabel, showMore } = useShowMore(groups ?? [], FIRST_SHOWN, ROWS);
  const maintained = repos.filter((r) => r.readable !== false && r.my_role === "admin").length;

  const remove = async (name: string) => {
    if (
      !(await confirmAction({
        title: `Delete the group ${name}?`,
        message: "Agents can no longer search or trace across it. The repositories and their indexes stay as they are.",
        confirmLabel: "Delete group",
        danger: true,
      }))
    )
      return;
    deleted.current = name;
    try {
      await deleteRepoGroup(org, name);
      toast(`Deleted ${name}`, "ok");
    } catch (e) {
      toastError(`Couldn't delete ${name}`, e);
    }
    reread();
  };

  const absent = isOpAbsent(error);

  return (
    <section aria-labelledby={HEADING} className="mt-8">
      <div className="flex flex-wrap items-end justify-between gap-3 mb-3">
        <div className="min-w-0">
          <SectionHeading level={2} id={HEADING} label="Repository groups" focusable />
          <p className="text-xs text-text-muted max-w-2xl">
            Branches of several repositories that agents read together: a search or a caller lookup on a group reads
            every member, and callers of a route or contract one member serves show up from the others.
          </p>
        </div>
        {/* One button for the empty and the listed section, which stays as the first group
            comes or the last goes: the dialog hands the focus back to it. */}
        {!absent && groups !== null && (
          <Unavailable reason={maintained < MIN_GROUP_MEMBERS ? "A group needs two branches you maintain." : null}>
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setEditing({ group: null })}>
              New group
            </Button>
          </Unavailable>
        )}
      </div>
      {absent ? (
        <p className="m-0 text-sm text-text-muted">This server does not serve repository groups yet.</p>
      ) : groups === null ? (
        error ? (
          <ListState kind="error" things="repository groups" error={error} onRetry={reread} />
        ) : (
          <Loading layout="inline" label="Loading the repository groups" />
        )
      ) : (
        <>
          {error !== null && (
            <p className="mb-2 text-xs text-text-muted" role="status">
              {`Showing the last read; couldn't refresh the repository groups: ${errorLine(error, { read: true })}`}
            </p>
          )}
          {groups.length === 0 ? (
            <p className="m-0 rounded-lg border border-dashed border-border p-4 text-sm text-text-muted">
              No repository group yet. A maintainer of several repositories groups them so agents can search and trace
              calls across them.
            </p>
          ) : (
            <ul ref={list} className="space-y-2" aria-label="Repository groups" aria-busy={reading || undefined}>
              {shown.map((g) => (
                <GroupRow
                  key={g.repo_group}
                  g={g}
                  views={memberViews(g, byNs, delegated)}
                  reason={changeReason(g, byNs, whoami)}
                  delegated={delegated}
                  onRequest={onRequest}
                  onEdit={() => setEditing({ group: g })}
                  onDelete={() => void remove(g.repo_group)}
                />
              ))}
            </ul>
          )}
          {moreLabel && (
            <Link component="button" type="button" size="sm" onClick={showMore}>
              {moreLabel}
            </Link>
          )}
        </>
      )}
      {editing && (
        <Suspense fallback={null}>
          <RepoGroupDialog
            org={org}
            repos={repos}
            group={editing.group}
            taken={taken}
            onClose={() => setEditing(null)}
            onSaved={() => {
              setEditing(null);
              reread();
            }}
            onStale={reread}
            onRequestMaintainer={(row) => onRequest(row, "admin")}
          />
        </Suspense>
      )}
    </section>
  );
});

function GroupRow({
  g,
  views,
  reason,
  delegated,
  onRequest,
  onEdit,
  onDelete,
}: {
  g: RepositoryGroup;
  views: MemberView[];
  /** Why Edit and Delete are unavailable, or null. */
  reason: string | null;
  delegated: boolean;
  onRequest: (row: CodeRepoSummary, role: JoinRole) => void;
  onEdit: () => void;
  onDelete: () => void;
}) {
  return (
    <li data-group={g.repo_group}>
      <ListRow
        trailing={
          <RowMenu
            name={g.repo_group}
            items={[
              { label: "Edit", icon: "pencil", onSelect: onEdit, reason },
              { label: "Delete", icon: "trash", danger: true, onSelect: onDelete, reason },
            ]}
          />
        }
      >
        <div className="font-mono text-xs break-all">{g.repo_group}</div>
        {g.description && <p className="m-0 mt-0.5 text-sm break-words">{g.description}</p>}
        <ul className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1.5" aria-label={`Members of ${g.repo_group}`}>
          {views.map((v) => (
            <li key={v.namespace} className="min-w-0 max-w-full">
              <Member v={v} delegated={delegated} onRequest={onRequest} />
            </li>
          ))}
          {g.hidden_members > 0 && (
            <li className="text-xs text-text-muted">{`and ${repositories(g.hidden_members)} you cannot see`}</li>
          )}
        </ul>
      </ListRow>
    </li>
  );
}

/** A member: a chip when the caller reads it; else its label and what the caller can do. A
 *  closed one says why as the repository's card does (`closedHint`), else that its rule
 *  takes no reader. */
function Member({
  v,
  delegated,
  onRequest,
}: {
  v: MemberView;
  delegated: boolean;
  onRequest: (row: CodeRepoSummary, role: JoinRole) => void;
}) {
  if (v.readable) return <Chip label={v.label} />;
  if (!v.row) return <span className="font-mono text-xs break-all">{v.namespace}</span>;
  const row = v.row;
  const verb = v.state === "open" ? "Join" : v.state === "approval" ? "Request access" : null;
  const note =
    v.state === "pending"
      ? "requested"
      : v.state === "closed"
        ? (closedHint(row, delegated) ?? "closed to new readers")
        : "joined, not readable";
  return (
    <span className="inline-flex flex-wrap items-center gap-x-1.5 text-xs">
      <span className="break-words">{v.label}</span>
      {verb ? (
        <Link
          component="button"
          type="button"
          size="sm"
          aria-label={`${verb}: ${v.label}`}
          onClick={() => onRequest(row, "viewer")}
        >
          {verb}
        </Link>
      ) : (
        <span className="text-text-muted">{note}</span>
      )}
    </span>
  );
}
