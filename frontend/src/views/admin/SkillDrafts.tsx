import { useRef, useState, type MouseEvent } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { listSkillDrafts, type SkillRow } from "../../api";
import { SkillsLink } from "../../components/SkillsLink";
import { TableSkeleton } from "../../components/Skeleton";
import { toastError } from "../../components/Toast";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { fmtInt } from "../../lib/format";
import { isModifiedClick } from "../../lib/graphLink";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { navigationHref, useIdentity, useStore } from "../../lib/state";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { NotServed } from "../skills/NotServed";
import { authorName, reviewQuery } from "../skills/revision";

const HEADERS = [{ label: "Skill" }, { label: "Draft" }, { label: "Saved by" }, { label: "Saved", width: "120px" }];

/** What a draft is to the skill's readers, from the row: an update to the revision they are
 *  served, a skill none of them is served yet, or a draft of a skill that was archived. */
function draftLabel(row: SkillRow): string {
  if (row.published_revision) return `Update to revision ${row.published_revision}`;
  return row.state === "archived" ? "Draft of an archived skill" : "New skill";
}

/** A draft whose author's token is a service account's: the server records such an author
 *  as `process:<subject>`. */
const savedByService = (author: string) => author.startsWith("process:");

/**
 * Skills: the skill drafts that wait in the namespace, one row a skill, with who saved the
 * draft, when, and whether it is a new skill or an update to the revision readers are
 * served. A row opens the skill's page on Changes at the draft's revision, where it is
 * published or sent back; the panel holds no decision.
 *
 * It reads when the tab opens, for a writer, to whom the server lists drafts, and a page at
 * a time past the first; the Review queue says that an admin decides them. A viewer sees
 * the role it needs, and nothing is read. A deployment that does not serve skills says so
 * in one line.
 */
export function SkillDraftsPanel() {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  // `skill.list` names the drafts to a role that may save one.
  const reason = useOpReason("skill.save", identity.namespace);
  const [rows, setRows] = useState<SkillRow[] | null>(null);
  // The server's count over every page; null when it answered none.
  const [total, setTotal] = useState<number | null>(null);
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  // The panel is keyed by namespace, so a page that lands after it goes is dropped.
  const mounted = useMounted();
  const listBox = useRef<HTMLDivElement | null>(null);
  const nav = useRowNav({ enabled: (rows?.length ?? 0) > 0 });
  const markShown = useLastPageFocus({
    loading: loadingMore,
    more: cursor !== "",
    rows: () =>
      [...(listBox.current?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [
        el.dataset.key ?? "",
        el,
      ]),
    fallback: () => null,
  });
  const scope = { org: identity.org, namespace: identity.namespace };

  useAbortableEffect(
    (signal, live) => {
      // What is held may be another role's answer, or a failed read's.
      setRows(null);
      setTotal(null);
      setCursor("");
      setError(null);
      if (reason) return;
      listSkillDrafts(scope, { signal })
        .then((page) => {
          if (!live()) return;
          setRows(page.skills ?? []);
          setTotal(typeof page.total === "number" ? page.total : null);
          setCursor(page.next_cursor ?? "");
        })
        .catch((e: unknown) => live() && setError(e));
    },
    [identity.org, identity.namespace, reload, reason],
  );

  const loadMore = async () => {
    if (!cursor || loadingMore || !rows) return;
    markShown(rows.map((row) => row.name));
    setLoadingMore(true);
    try {
      const page = await listSkillDrafts(scope, { cursor });
      if (!mounted.current) return;
      setRows((held) => [...(held ?? []), ...(page.skills ?? [])]);
      setCursor(page.next_cursor ?? "");
      // The server counts on every page: a draft saved or decided since the first changes it.
      if (typeof page.total === "number") setTotal(page.total);
    } catch (e) {
      if (mounted.current) toastError("Couldn't load more drafts", e, { read: true });
    } finally {
      if (mounted.current) setLoadingMore(false);
    }
  };

  if (reason) return <p className="m-0 text-sm text-text-muted">{reason}</p>;
  if (error)
    return isOpAbsent(error) ? (
      <NotServed />
    ) : (
      <ListState kind="error" things="skill drafts" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (rows !== null && rows.length === 0 && !cursor)
    return (
      <ListState
        kind="empty"
        icon="puzzle-piece"
        title="No skill draft waits in this namespace"
        description="A draft a writer saves is listed here until an administrator publishes it or sends it back."
        actions={<SkillsLink>Open Skills</SkillsLink>}
      />
    );

  const open = (e: MouseEvent, query: Record<string, string>) => {
    if (isModifiedClick(e)) return;
    e.preventDefault();
    navigate("skills", { query, back: "Review queue" });
  };
  return (
    <div>
      <p className="mb-3 max-w-2xl text-sm text-text-muted">
        Skill drafts that wait for review in this namespace. A row opens the skill's page, where the draft is published
        or sent back.
      </p>
      {/* The server's count, never the rows on hand: absent when it answered none. */}
      {rows !== null && total !== null && (
        <p className="tabular mb-3 text-sm text-text-muted">
          {rows.length < total
            ? `First ${fmtInt(rows.length)} of ${fmtInt(total)} drafts`
            : `${fmtInt(total)} ${total === 1 ? "draft" : "drafts"}`}
        </p>
      )}
      {/* The first read is the table's header over a skeleton. */}
      <div
        ref={(el) => {
          listBox.current = el;
          nav(el);
        }}
      >
        <Table
          aria-label="Skill drafts"
          aria-busy={rows === null || loadingMore || undefined}
          noDataMessage={rows === null ? <TableSkeleton label="Loading skill drafts" /> : undefined}
          size="sm"
          headers={HEADERS}
          rows={(rows ?? []).flatMap((row) => {
            const draft = row.open_draft;
            // Only a row the read answered a draft for: the tab infers none.
            if (!draft) return [];
            const query = reviewQuery(row.namespace, row.name, draft.revision);
            return [
              {
                id: row.name,
                items: [
                  {
                    label: (
                      <Link
                        href={navigationHref("skills", query)}
                        data-row-open=""
                        data-key={row.name}
                        size="sm"
                        weight="mono"
                        className="break-all"
                        onClick={(e: MouseEvent) => open(e, query)}
                      >
                        {row.name}
                      </Link>
                    ),
                  },
                  { label: <span className="text-sm">{draftLabel(row)}</span> },
                  {
                    label: (
                      <span className="text-sm">
                        {draft.author ? authorName(draft.author) : "—"}
                        {savedByService(draft.author) && (
                          <span className="block text-xs text-text-muted">
                            saved by a service account
                            {draft.source_class === "derived" && ", from recorded work"}
                          </span>
                        )}
                      </span>
                    ),
                  },
                  { label: <ListTime time={draft.saved_at} quiet className="text-text-muted" /> },
                ],
              },
            ];
          })}
        />
      </div>
      {cursor && (
        <BusyButton
          type="secondary"
          htmlType="button"
          fillWidth
          className="mt-3"
          busy={loadingMore}
          onClick={() => void loadMore()}
        >
          Load more
        </BusyButton>
      )}
    </div>
  );
}
