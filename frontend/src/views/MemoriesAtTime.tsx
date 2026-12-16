import { useId, useRef, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import type { Identity, MemoryListEntry } from "../api";
import { showChangedSince } from "../components/ChangeList";
import { MemoryTabs } from "../components/MemoryTabs";
import { PastTimeControl, type PastTime } from "../components/PastTimeControl";
import { ScopeBadge } from "../components/ScopeBadge";
import { RowSkeleton } from "../components/Skeleton";
import { Alert, ListRow, LoadingSkeleton, PageHeader } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { ListToolbar, ListToolbarSearch } from "../components/ui/ListToolbar";
import { PageContainer } from "../layout/PageContainer";
import { displayAgent, formatValue } from "../lib/format";
import { namesWriter, rowIdOf } from "../lib/memoriesSearch";
import { useStore } from "../lib/state";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { usePastMemoryList } from "./memoryListReads";

/** What happened to a key after the version listed. A key unchanged since has no badge. */
const SINCE: Record<string, { text: string; state: BadgeState }> = {
  changed: { text: "changed since", state: "warning" },
  deleted: { text: "deleted since", state: "danger" },
};

/** Why the controls that read today's memories are off while a time is chosen. */
const TODAY_ONLY = "Search, status and recently deleted read today's memories. Choose Today to use them.";

/** A page may end before the namespace does without listing a row: the page says that
 *  only part was read, where a list that grew by nothing would read as a list that ended. */
const PART_READ = "No memory among the keys read last was held then. Load more reads the keys that follow.";

/** Why an entry shows no text, or null when it shows its text. */
function noText(entry: MemoryListEntry): string | null {
  if (entry.withheld) return "Withheld: the text matches a deletion and is not shown.";
  if (entry.verdict === "redacted") return "Redacted: the text of this version is not kept.";
  if (entry.sensitivity === "high") return "High sensitivity: open the memory to read it.";
  return null;
}

/**
 * The Memories page at another time: the keys the namespace held then, in key order, read
 * a page at a time and never polled. Each row says when its version was recorded and what
 * happened to the key since; a redacted or withheld row shows no text and says which.
 */
export function MemoriesAtTime({
  identity,
  time,
  onTime,
  children,
}: {
  identity: Identity;
  time: PastTime;
  onTime: (next: PastTime) => void;
  children?: ReactNode;
}) {
  const inspect = useStore((s) => s.inspect);
  const { list, loadMore, retry } = usePastMemoryList(identity, time);
  const reason = useId();
  const answered = list.state === "answered" ? list : null;
  const timeBox = useRef<HTMLDivElement | null>(null);
  const listBox = useRef<HTMLDivElement | null>(null);
  // The last page removes Load more, which held the focus: the first row it added takes
  // it, and the first time field when no page listed a row.
  const markShown = useLastPageFocus({
    loading: answered?.more ?? false,
    more: Boolean(answered?.nextCursor),
    rows: () =>
      [...(listBox.current?.querySelectorAll<HTMLElement>("[data-row-key]") ?? [])].map((el) => [
        el.dataset.rowKey ?? "",
        el,
      ]),
    fallback: () => timeBox.current?.querySelector("input") ?? null,
  });
  const open = (e: MemoryListEntry) =>
    inspect(
      e.memory_key,
      namesWriter(e)
        ? { agent: e.agent, userId: e.user_id, sessionId: e.session_id, namespace: identity.namespace, exact: true }
        : { agent: e.agent, namespace: identity.namespace },
    );
  return (
    <PageContainer className="pb-24">
      <PageHeader title="Memories" description="What this namespace held at another time.">
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="memories" />
      {children}
      <div className="mb-3" ref={timeBox}>
        <PastTimeControl
          time={time}
          onChange={onTime}
          coverage={answered?.coverage ?? null}
          // The coverage preflight takes no IDs. With required fields, use the list's own coverage.
          scope={children ? null : { org: identity.org, namespace: identity.namespace }}
        />
        {time.knownAsOf && (
          <Button type="empty" htmlType="button" className="mt-2" onClick={() => showChangedSince(time.knownAsOf)}>
            Changed since
          </Button>
        )}
      </div>
      <ListToolbar
        label="Search and filters"
        count={answered && <span>{`${answered.entries.length.toLocaleString()} listed · Ordered by key`}</span>}
      >
        <ListToolbarSearch>
          <SearchField
            value=""
            onChange={() => {}}
            disabled
            placeholder="Search reads today's memories"
            aria-label="Search memories"
            aria-describedby={reason}
          />
        </ListToolbarSearch>
        <Select
          value="live"
          disabled
          triggerProps={{ "aria-label": "Status", "aria-describedby": reason }}
          className="hidden w-44 shrink-0 sm:block"
        >
          <Select.Item value="live">Live</Select.Item>
        </Select>
      </ListToolbar>
      <p id={reason} className="mb-3 text-xs text-text-muted">
        {TODAY_ONLY}
      </p>

      {list.state === "loading" && (
        <LoadingSkeleton label="Loading memories as recorded then">
          <div className="space-y-2">
            <RowSkeleton kind="memory" />
            <RowSkeleton kind="memory" />
          </div>
        </LoadingSkeleton>
      )}
      {list.state === "failed" && <ListState kind="error" things="memories" error={list.message} onRetry={retry} />}
      {answered && answered.entries.length === 0 && !answered.nextCursor && (
        <p className="text-sm text-text-muted">Nothing was held under this namespace at that time.</p>
      )}
      {answered && (
        <div className="space-y-2" data-testid="memories-at-time" ref={listBox}>
          {answered.entries.map((e) => {
            const since = e.since ? SINCE[e.since] : undefined;
            const why = noText(e);
            const rowKey = rowIdOf(identity.namespace, e);
            return (
              <ListRow key={rowKey}>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="empty"
                    htmlType="button"
                    className="list-row-control"
                    data-row-key={rowKey}
                    onClick={() => open(e)}
                  >
                    {e.memory_key}
                  </Button>
                  {since && <Badge size="sm" state={since.state} text={since.text} />}
                  <span className="text-xs text-text-muted">
                    {e.recorded_at ? `recorded ${e.recorded_at}` : ""}
                    {e.agent ? ` · ${displayAgent(e.agent)}` : ""}
                  </span>
                </div>
                {why ? (
                  <p className="mt-1 text-sm text-text-muted">{why}</p>
                ) : (
                  <pre className="mt-1 whitespace-pre-wrap break-words text-sm">{formatValue(e.value)}</pre>
                )}
              </ListRow>
            );
          })}
        </div>
      )}
      {answered?.moreError && (
        <Alert role="alert" state="danger" size="small" className="mt-3" text={answered.moreError} />
      )}
      {answered?.nextCursor && answered.lastEmpty && (
        <p role="status" className="mt-3 text-sm text-text-muted">
          {PART_READ}
        </p>
      )}
      {answered?.nextCursor && (
        <div className="mt-4">
          <BusyButton
            type="secondary"
            htmlType="button"
            busy={answered.more}
            onClick={() => {
              markShown(answered.entries.map((e) => rowIdOf(identity.namespace, e)));
              loadMore();
            }}
          >
            Load more
          </BusyButton>
        </div>
      )}
    </PageContainer>
  );
}
