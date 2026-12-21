import { startTransition, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import {
  searchConversations,
  listConversationThreads,
  getNamespace,
  setConversationLogging,
  THREADS_MAX_OFFSET,
  type ConversationHit,
  type ConversationSearchAnswer,
  type ConversationThreadSummary,
} from "../api";
import { setViewParam, urlParam, useStore, useIdentity } from "../lib/state";
import { closeEntryThread, openEntryThread } from "./conversationsEntry";
import { callReason, roleReason } from "../lib/callReason";
import { confirmAction } from "../components/ConfirmDialog";
import { canWrite, useNamespaceRoleRead } from "../lib/namespaceRole";
import { RowSkeleton, Skeleton } from "../components/Skeleton";
import { ListRow, LoadingSkeleton, PageHeader, SectionHeading } from "../components/ui";
import { ListPager } from "../components/ui/ListPager";
import { RowMenu } from "../components/ui/RowMenu";
import { ListState } from "../components/ui/ListState";
import { ListTime } from "../components/ui/ListTime";
import { ListToolbar, ListToolbarSearch } from "../components/ui/ListToolbar";
import { DraftSearch } from "../components/ui/DraftSearch";
import { toast, toastError } from "../components/Toast";
import { AgentBadge } from "../components/AgentBadge";
import { displayAgent, truncate, sentenceCase } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { useRowNav } from "../lib/useRowNav";
import { PHONE_QUERY, useMedia } from "../lib/useMedia";
import { IconButton } from "../components/IconButton";
import { SessionHandoff } from "../components/SessionHandoff";
import { SessionBriefsSection } from "../components/SessionBriefsSection";
import { PageContainer } from "../layout/PageContainer";
import { ScopeBadge } from "../components/ScopeBadge";
import {
  speakerLabel,
  ThreadReplayDialog,
  threadTitle,
  UNTITLED_THREAD,
  type ReplayThread,
} from "../components/ThreadReplayDialog";
import { deleteSession, ThreadActions } from "../flows/ThreadActions";
import { TurnWindowDialog, type OpenTurns } from "./TurnWindowDialog";

const THREADS_PAGE = 30;

/** What turning recording on means in a shared namespace (the plugin's notice to its members
 *  says the same). */
const RECORDS_EVERYONE =
  "records everyone's coding sessions (prompts and text replies, secrets removed), and its members can search them.";
/** What recording keeps, off and on: with it off, Loom still keeps and searches the turns it
 *  learns memories from. */
const RECORDING_OFF_ON =
  "Off: Loom keeps only the prompts and replies it learns memories from, searchable by words. On: every turn, with titles, searchable by meaning.";

// The fields the Sessions list reads of a thread.
const THREADS_FIELDS = ["thread_id", "agent", "msg_count", "title", "last_role", "last_seen", "last_content_excerpt"];
// The hit lines a thread's search row shows; its match count says how many it has.
const HIT_LINES = 3;
/** Under a search hit's session that was not recorded: its turns were kept for memories only,
 *  so there is no thread to replay, only the turns around each hit. */
const KEPT_ONLY = "Kept for memories; this session was not recorded.";

/** How the box reads: its words rank the turns by words and meaning, and a part in quotes is a
 *  phrase every hit holds. */
const QUOTES_HINT = 'Put a phrase in "quotes" to match it exactly.';
/** Only mine narrows a search; the recent threads stay every writer's. */
const MINE_SEARCH_ONLY = "Applies to the search.";
/** More turns matched than one search scores: the newest were scored. */
const OLDER_NOT_SEARCHED = "Older matches were not searched.";
/** A previous build, during a rolling upgrade, ignores `phrase` and `mine` (it names them in
 *  `ignored_args`) and answers turns that do not hold the phrase or are not the caller's. */
const SEARCH_NOT_SERVED = "This server does not support this search yet; try again shortly.";
/** The longest phrase the server takes. */
const PHRASE_MAX_CHARS = 200;

/** The box's text as a phrase the server takes. A longer one, such as a pasted error line,
 *  is cut at its last space within the limit: every turn that holds the whole text holds
 *  that start of it too, and the rest is ranked by as words. A start with no space in it is
 *  no phrase. */
function phraseOf(text: string): string {
  const phrase = text.trim();
  if (phrase.length <= PHRASE_MAX_CHARS) return phrase;
  // One character past the limit tells a cut between words from a cut through a word. ASCII
  // whitespace ends a token for both of the server's phrase checks (its word index and its
  // pattern); cutting at the punctuation they also share would copy both separator sets here.
  const cut = phrase.slice(0, PHRASE_MAX_CHARS + 1).search(/[ \t\n\v\f\r]+[^ \t\n\v\f\r]*$/);
  return cut > 0 ? phrase.slice(0, cut) : "";
}

// Straight, curly and low quote marks; any of them opens or closes a part, as quoting
// conventions differ in which comes first.
const MARKS = '"\u201c\u201d\u201e';
const QUOTE_MARKS = new RegExp(`[${MARKS}]`, "g");
// The box's quoted parts, paired left to right.
const QUOTED = new RegExp(`[${MARKS}]([^${MARKS}]*)[${MARKS}]`, "g");

/** What the search sends for the box's text: its first part in quotes as the phrase every hit
 *  holds, the rest as the words to rank by, under the server's default mode, which fuses the
 *  words and meaning rankings. Only quotes: the box is searched by phrase alone, newest first.
 *  A stray quote mark is no word to rank by; a box of marks alone is sent as typed. */
// ponytail: the server takes one phrase; a second quoted part is searched as words.
function searchArgs(text: string): { query: string; phrase?: string } {
  const quoted = [...text.matchAll(QUOTED)].find((m) => m[1].trim());
  const phrase = quoted ? phraseOf(quoted[1]) : "";
  // A long quoted part's text past the cut is ranked by as words.
  const tail = quoted && phrase ? quoted[1].trim().slice(phrase.length) : "";
  const words =
    quoted && phrase ? `${text.slice(0, quoted.index)} ${tail} ${text.slice(quoted.index + quoted[0].length)}` : text;
  const rest = words.replace(QUOTE_MARKS, " ").replace(/\s+/g, " ").trim();
  return phrase ? { query: rest, phrase } : { query: rest || text };
}

/** A listed thread's name: its title, else the user's message the list carries (its last
 *  turn, when that is the user's), else "" ("Untitled thread"). The list has no first
 *  user message; the replay names the thread by it once its turns are read. */
function listedTitle(t: ConversationThreadSummary): string {
  return threadTitle(t.title, t.last_role === "user" ? t.last_content_excerpt : "");
}

/** `text` with each word of the query that it holds in 600 weight: Click UI has no
 *  highlight colour, so a match is set in bold, never coloured. */
function emphasize(text: string, query: string) {
  const words = query
    .trim()
    .split(/\s+/)
    .filter((w) => w.length > 1)
    .map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (words.length === 0) return text;
  const re = new RegExp(`(${words.join("|")})`, "gi");
  return text.split(re).map((part, i) =>
    i % 2 === 1 ? (
      <strong key={i} className="font-semibold">
        {part}
      </strong>
    ) : (
      part
    ),
  );
}

export function Conversations() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const roleHere = roleRead.role;
  const pendingConversationThread = useStore((s) => s.pendingConversationThread);
  const clearPendingConversationThread = useStore((s) => s.clearPendingConversationThread);
  // The search last sent (on Enter); the box keeps what is typed, so a keystroke does not
  // render the threads. Clearing a search bumps `searchBox` to empty it.
  const [q, setQ] = useState("");
  const [searchBox, setSearchBox] = useState(0);
  // The last search's answer: its hits and the notes about them; null with no search.
  const [answer, setAnswer] = useState<ConversationSearchAnswer | null>(null);
  const hits = answer?.hits ?? null;
  const [busy, setBusy] = useState(false);
  // Whether only the caller's own sessions are searched.
  const [mine, setMine] = useState(false);
  // Filter the namespace-wide thread list down to one agent (claude-code,
  // claude-desktop, …). Threads are scoped to the namespace; an agent filter
  // keeps you from staring at every tool's sessions at once.
  const [agentFilter, setAgentFilter] = useState("*");
  // The namespace's Record conversations switch (null = not yet loaded).
  const [loggingEnabled, setLoggingEnabled] = useState<boolean | null>(null);
  // The namespace is the caller's own: a writer sets its switch, with no confirmation.
  const [ownNamespace, setOwnNamespace] = useState(false);
  // That read failed: the switch stays unknown, and the empty state offers no connect.
  const [loggingUnread, setLoggingUnread] = useState(false);
  // Recent threads landing — populated on mount so a user with no
  // query sees what's there instead of a dead-end empty state. Also
  // shown beneath a "no matches" search result so users have a
  // recovery path instead of just "try a different phrase."
  const [threads, setThreads] = useState<ConversationThreadSummary[] | null>(null);
  // Thread-list read failure, shown inline with a Retry.
  const [threadsError, setThreadsError] = useState<unknown>(null);
  // A failed search: said with a Retry, never as "no matches".
  const [searchError, setSearchError] = useState<unknown>(null);
  // The query the hits on screen answer, for the matched words' weight.
  const [hitsFor, setHitsFor] = useState("");
  // The words a hit line bolds: the phrase's and the rest of the box, without the quotes.
  const searched = searchArgs(hitsFor);
  const emphasized = `${searched.phrase ?? ""} ${searched.query}`;
  const [threadsRetry, setThreadsRetry] = useState(0);
  // Threads come a page at a time, most recently active first, over the past year.
  const [threadPage, setThreadPage] = useState(0);
  // The page the threads on screen came from: the pager pages from it, so a second Next
  // while a page loads asks for that same page again.
  const [shownThreadPage, setShownThreadPage] = useState(0);
  // The agent filter those threads were read for: under another, the pager pages from the
  // page asked for instead.
  const [shownThreadAgent, setShownThreadAgent] = useState<string | null>(null);
  const [threadsReading, setThreadsReading] = useState(false);
  const [threadsPaged, setThreadsPaged] = useState(true);
  // Known only once the page after the last full one comes back empty (without a total the
  // pager goes no further than the next page).
  const [threadsTotal, setThreadsTotal] = useState<number | undefined>(undefined);
  const [seenAgents, setSeenAgents] = useState<string[]>([]);
  // The first page's threads: a new one on top makes a learned total out of date.
  const firstPageRef = useRef<Set<string>>(new Set());
  // Selected thread for the message-replay dialog. Click a thread
  // card OR a search-hit thread header → the dialog reads the full messages and shows them.
  const [openThread, setOpenThread] = useState<ReplayThread | null>(null);
  // The search hit whose turns are open, which is the page's URL (`?ref=`): a reload or a
  // copied link reopens it. A hit opens in its own namespace; a link reads the ref in the
  // page's, and the server then looks in the caller's other namespaces.
  const [openTurns, setOpenTurns] = useState<OpenTurns | null>(() => {
    const ref = urlParam("ref");
    return ref ? { ref, namespace: identity.namespace } : null;
  });
  // Bumped per search and per namespace change: only the latest search writes hits.
  const searchSeq = useRef(0);
  // Bumped per namespace change: a logging write that fails after the change must not
  // revert the new namespace's Record conversations switch.
  const scopeGen = useRef(0);

  // Hits, threads, the agent filter and the Record conversations switch belong to the
  // namespace they were read for; a namespace change clears them during render, so B's
  // first read asks for its own first page under every agent, and B never shows A's rows
  // or toggles A's value.
  const namespaceKey = `${identity.org}/${identity.namespace}`;
  const [stateFor, setStateFor] = useState(namespaceKey);
  if (stateFor !== namespaceKey) {
    setStateFor(namespaceKey);
    setAnswer(null);
    setOpenTurns(null);
    setSearchError(null);
    setBusy(false);
    setThreads(null);
    setThreadPage(0);
    setShownThreadPage(0);
    setSeenAgents([]);
    setThreadsPaged(true);
    setThreadsTotal(undefined);
    setAgentFilter("*");
    setLoggingEnabled(null);
    setOwnNamespace(false);
    setLoggingUnread(false);
  }
  // Answers already in flight for the namespace left are dropped by their sequence numbers.
  useEffect(() => {
    searchSeq.current += 1;
    scopeGen.current += 1;
  }, [identity.org, identity.namespace]);

  useAbortableEffect(
    (signal, live) => {
      setThreadsError(null);
      setThreadsReading(true);
      listConversationThreads(
        { org: identity.org, namespace: identity.namespace },
        {
          limit: THREADS_PAGE,
          offset: threadPage * THREADS_PAGE,
          window_days: 365,
          agent: agentFilter,
          signal,
          fields: THREADS_FIELDS,
        },
      )
        .then((r) => {
          if (!live()) return;
          setThreadsReading(false);
          const rows = r.threads || [];
          // A build that predates `offset` names it in ignored_args and answers the first
          // page again: stay on it and offer no further page.
          if (threadPage > 0 && (r.ignored_args ?? []).includes("offset")) {
            setThreadsPaged(false);
            setThreadPage(0);
            return;
          }
          if (threadPage === 0) {
            // New threads at the top: a total learned from an empty page past the end is
            // out of date, and the pager pages on without one until it learns it again.
            const before = firstPageRef.current;
            if (before.size > 0 && rows.some((t) => !before.has(t.thread_id))) setThreadsTotal(undefined);
            firstPageRef.current = new Set(rows.map((t) => t.thread_id));
          } else if (rows.length === 0) {
            // The pager reaches a page only from the full page before it, so this empty one
            // says how many threads there are; the list stays on the page shown.
            setThreadsTotal(threadPage * THREADS_PAGE);
            setThreadPage(threadPage - 1);
            return;
          }
          setShownThreadPage(threadPage);
          setShownThreadAgent(agentFilter);
          setThreads(rows);
          setSeenAgents((prev) => Array.from(new Set([...prev, ...rows.map((t) => t.agent)])).sort());
        })
        .catch((e) => {
          if (!live()) return;
          setThreadsReading(false);
          // An empty list that is really a failed read looked like "no
          // conversations yet".
          setThreadsError(e);
          setThreads([]);
        });
    },
    [identity.org, identity.namespace, threadsRetry, threadPage, agentFilter],
  );
  // The Record conversations switch is the namespace's, read once per namespace, not
  // per page.
  useAbortableEffect(
    (signal, live) => {
      getNamespace(identity, { signal })
        .then((n) => {
          if (!live()) return;
          setLoggingEnabled(n?.conversation_logging_enabled ?? true);
          setOwnNamespace(n?.own === true);
          setLoggingUnread(false);
        })
        .catch(() => {
          if (!live()) return;
          setLoggingEnabled(null);
          setLoggingUnread(true);
        });
    },
    [identity.org, identity.namespace],
  );

  // The threads come back in a transition, so the emptied box paints before a page of
  // thread rows mounts (about 200 ms at 4x CPU). A search still in flight is dropped.
  const clearSearch = () => {
    searchSeq.current += 1;
    setBusy(false);
    startTransition(() => {
      setQ("");
      setAnswer(null);
      setSearchError(null);
    });
  };

  const run = async (text: string, onlyMine = mine) => {
    if (!text.trim()) return;
    const seq = ++searchSeq.current;
    setBusy(true);
    setSearchError(null);
    try {
      const { query, phrase } = searchArgs(text);
      const r = await searchConversations(identity, query, { phrase, mine: onlyMine, top_k: 50, agent: agentFilter });
      if (seq !== searchSeq.current) return;
      const ignored = r.ignored_args ?? [];
      if (ignored.includes("phrase") || ignored.includes("mine")) {
        setSearchError(SEARCH_NOT_SERVED);
        setAnswer(null);
        return;
      }
      setAnswer({ ...r, hits: r.hits || [] });
      setHitsFor(text);
    } catch (e) {
      if (seq !== searchSeq.current) return;
      setSearchError(e);
      setAnswer(null);
    } finally {
      if (seq === searchSeq.current) setBusy(false);
    }
  };

  // Group search hits by thread so multiple matches in the same
  // conversation collapse to one card with a hit count, not N
  // duplicates. Within a thread, hits stay in server order (relevance).
  // A search spans the caller's namespaces, so a hit opens in its own one.
  // Hits carry no agent; the recent-threads list names it when it holds
  // the thread.
  const groupedHits = useMemo(() => {
    if (!hits) return null;
    const byThread = new Map<string, ConversationHit[]>();
    for (const h of hits) {
      const key = `${h.namespace || identity.namespace}/${h.thread_id}`;
      const arr = byThread.get(key) || [];
      arr.push(h);
      byThread.set(key, arr);
    }
    const listed = new Map((threads || []).map((t) => [t.thread_id, t] as const));
    return Array.from(byThread.entries()).map(([key, items]) => {
      const { thread_id } = items[0];
      const namespace = items[0].namespace || identity.namespace;
      const known = namespace === identity.namespace ? listed.get(thread_id) : undefined;
      // Named as the list names it, else by its hits' title, else by the earliest thing the
      // user said among the hits.
      const firstUser = [...items].sort((a, b) => a.ts.localeCompare(b.ts)).find((h) => h.said === "user");
      const title =
        (known && listedTitle(known)) || threadTitle(items.find((h) => h.title)?.title, firstUser?.content_excerpt);
      const newest = items.reduce((a, b) => (b.ts > a.ts ? b : a)).ts;
      // Evidence hits only: kept for memories, never recorded, so there is no thread to replay.
      const recorded = items.some((h) => h.source !== "evidence");
      // The server says it per hit, the same for every hit of a session.
      const deletable = items.some((h) => h.deletable === true);
      return { key, thread_id, namespace, agent: known?.agent, title, newest, recorded, deletable, hits: items };
    });
  }, [hits, threads, identity.namespace]);

  const matchCount =
    groupedHits === null
      ? ""
      : `${hits?.length} match${hits?.length === 1 ? "" : "es"} in ${groupedHits.length} thread${groupedHits.length === 1 ? "" : "s"}`;
  // The toolbar's status region says the count; this one says a search is under way.
  const searchStatus = busy ? "Searching…" : "";

  // The open thread is the page's URL (`?thread=`, with the namespace a hit of another was
  // read in): a reload or Back reopens it there.
  const openThreadDialog = useCallback(
    (thread_id: string, opts: Partial<Omit<ReplayThread, "thread_id" | "focusMsgId">> = {}) => {
      openEntryThread(thread_id, opts.namespace);
      setOpenThread({
        thread_id,
        namespace: opts.namespace || identity.namespace,
        hit: opts.hit,
        knownTitle: opts.knownTitle,
        by: opts.by,
      });
    },
    [identity.namespace],
  );

  const closeThreadDialog = () => {
    setOpenThread(null);
    closeEntryThread();
  };

  const openTurnsDialog = (turns: OpenTurns) => {
    setViewParam("ref", turns.ref);
    setOpenTurns(turns);
  };

  const closeTurnsDialog = () => {
    setOpenTurns(null);
    setViewParam("ref", null);
  };

  // A hit opens the turns around it; their dialog names an untitled session by its first
  // user turn once read. A hit from a previous build has no ref: it opens its thread, at the
  // hit's turn when a hit line was pressed.
  const openHit = (g: { thread_id: string; namespace: string; title: string }, h: ConversationHit, atTurn: boolean) => {
    if (h.ref) openTurnsDialog({ ref: h.ref, namespace: g.namespace, knownTitle: g.title || undefined, hit: h });
    else
      openThreadDialog(g.thread_id, {
        namespace: g.namespace,
        hit: atTurn ? h : undefined,
        knownTitle: g.title || UNTITLED_THREAD,
        by: h.by,
      });
  };

  // Only mine searches the text on screen again.
  const pickMine = (next: boolean) => {
    setMine(next);
    if (q) void run(q, next);
  };

  // After a session delete: the lists read again, so the session leaves them.
  const afterDelete = () => {
    setThreadsRetry((n) => n + 1);
    if (hits !== null) void run(hitsFor);
  };

  // Deep-link from a memory's "View source conversation" → open that thread.
  useEffect(() => {
    if (!pendingConversationThread) return;
    void openThreadDialog(pendingConversationThread.threadId, { namespace: pendingConversationThread.namespace });
    clearPendingConversationThread();
  }, [pendingConversationThread, openThreadDialog, clearPendingConversationThread]);

  // Each stays in view for a role that cannot call it, with the role it needs. A writer sets
  // the switch of their own namespace; elsewhere it is an admin's.
  const loggingReason = ownNamespace
    ? callReason("conversation.set_logging", roleRead, whoami, identity.namespace)
    : roleReason("admin", roleRead, whoami, identity.namespace);
  const canSetLogging = loggingReason === null;
  const renameReason = callReason("conversation.update", roleRead, whoami, identity.namespace);
  // The recent-threads list does not say which sessions the caller wrote, so its Delete is
  // an admin's; a writer deletes a session of their own from a search hit or its replay.
  const threadDeleteReason = roleReason("admin", roleRead, whoami, identity.namespace);

  const toggleLogging = async () => {
    if (loggingEnabled === null) return;
    const next = !loggingEnabled;
    const gen = scopeGen.current;
    // Turning a shared namespace's recording on lets every member read every session.
    if (next && !ownNamespace) {
      const ok = await confirmAction({
        title: `Record everyone's sessions in ${identity.namespace}?`,
        message: `${identity.namespace} ${RECORDS_EVERYONE}`,
        confirmLabel: "Record everyone's sessions",
        cancelLabel: "Cancel",
      });
      if (!ok || gen !== scopeGen.current) return;
    }
    setLoggingEnabled(next); // optimistic
    try {
      await setConversationLogging(identity, next);
      toast(next ? "Conversation recording on" : "Recording off: new turns are kept only for memories", "ok");
    } catch (e) {
      if (gen === scopeGen.current) setLoggingEnabled(!next); // revert
      toastError("Couldn't update", e);
    }
  };

  // One count, at the end of the toolbar: the matches of a search, the
  // threads shown (the total is known only once the last page is read), the last one while
  // a read is in flight, nothing on an error.
  // Under another agent filter the threads on screen are not the new list's: the pager has
  // nothing to page from until its first page answers.
  const threadsCurrent = shownThreadAgent === agentFilter;
  const pagerPage = threadsCurrent ? shownThreadPage : threadPage;
  const pageStart = shownThreadPage * THREADS_PAGE;
  const countText =
    hits !== null
      ? matchCount
      : threadsError || !threads || threads.length === 0
        ? ""
        : threadsTotal !== undefined
          ? `${(pageStart + 1).toLocaleString()}–${(pageStart + threads.length).toLocaleString()} of ${threadsTotal.toLocaleString()}`
          : `${threads.length.toLocaleString()} shown`;
  const loadingThreads = threads === null;
  const lastCount = useRef("");
  if (countText && !busy && !loadingThreads) lastCount.current = countText;
  const countShown = busy || (loadingThreads && hits === null) ? lastCount.current : countText;

  // One tab stop over each list's rows: the arrows move, Enter opens.
  const dialogOpen = openThread !== null || openTurns !== null;
  const threadsNav = useRowNav({ enabled: !dialogOpen && !!threads?.length });
  const hitsNav = useRowNav({ enabled: !dialogOpen && !!groupedHits?.length });

  const agentSelect = (className: string) =>
    seenAgents.length > 1 && (
      <Select
        value={agentFilter}
        onSelect={(value) => {
          setAgentFilter(value);
          setThreadsTotal(undefined);
          setThreadPage(0);
        }}
        triggerProps={{ "aria-label": "Agent" }}
        className={className}
      >
        <Select.Item value="*">Every agent</Select.Item>
        {seenAgents.map((a) => (
          <Select.Item key={a} value={a}>
            {displayAgent(a)}
          </Select.Item>
        ))}
      </Select>
    );

  const renderRecentThreads = (label = "Recent threads") => {
    if (!threads || threads.length === 0) return null;
    return (
      <div className="space-y-2">
        {/* A page change lands here; its ring shows where focus went. */}
        <div id="threads-list" tabIndex={-1}>
          <SectionHeading level={2} label={label} caption="active in the last year" />
        </div>
        <div ref={threadsNav} className="space-y-2">
          {threads.map((t) => {
            const title = listedTitle(t);
            return (
              <ListRow
                key={t.thread_id}
                data-thread-row=""
                data-focus-key={`thread:${t.thread_id}`}
                trailing={
                  <ThreadActions
                    identity={identity}
                    thread={{ thread_id: t.thread_id, agent: t.agent, title: t.title ?? "", label: title }}
                    renameReason={renameReason}
                    deleteReason={threadDeleteReason}
                    onChanged={() => setThreadsRetry((n) => n + 1)}
                  />
                }
              >
                <button
                  type="button"
                  data-row-open=""
                  onClick={() => openThreadDialog(t.thread_id, { knownTitle: title || UNTITLED_THREAD })}
                  className="list-row-open block w-full"
                >
                  {/* Line 1: the thread; right, when it was last active. */}
                  <span className="flex items-baseline gap-3">
                    <span
                      data-untitled={title ? undefined : ""}
                      className="min-w-0 flex-1 truncate text-sm font-semibold text-text data-[untitled]:text-text-muted"
                    >
                      {title || UNTITLED_THREAD}
                    </span>
                    <span className="shrink-0 text-xs text-text-muted">
                      <ListTime time={t.last_seen} quiet />
                    </span>
                  </span>
                  {/* Line 2: the last turn; right, who and how long. Under 640 px the right
                      part takes its own line. */}
                  <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
                    <span className="flex min-w-0 flex-1 basis-full items-center gap-2 sm:basis-0">
                      <span className="inline-flex shrink-0">
                        <Badge text={sentenceCase(t.last_role)} state="neutral" size="sm" />
                      </span>{" "}
                      <span className="min-w-0 flex-1 truncate">{truncate(t.last_content_excerpt, 140)}</span>
                    </span>
                    <span className="flex shrink-0 items-center gap-2 tabular">
                      {t.agent && <AgentBadge agent={t.agent} quiet />}
                      <span>
                        {t.msg_count.toLocaleString()} message{t.msg_count === 1 ? "" : "s"}
                      </span>
                    </span>
                  </span>
                </button>
              </ListRow>
            );
          })}
        </div>
        {threadsPaged && hits === null && (
          <ListPager
            label="Thread pages"
            page={pagerPage}
            shown={threadsCurrent ? threads.length : 0}
            busy={threadsReading}
            resetKey={`${identity.org}\n${identity.namespace}\n${agentFilter}`}
            pageSize={THREADS_PAGE}
            total={threadsTotal}
            maxOffset={THREADS_MAX_OFFSET}
            onPage={setThreadPage}
            topId="threads-list"
          />
        )}
      </div>
    );
  };

  const phone = useMedia(PHONE_QUERY);
  const loggingWhyId = useId();
  const quotesHintId = useId();
  const mineNoteId = useId();
  // Only mine filters a search only (conversation.threads has no writer filter, so the recent
  // threads list every writer's): ticked with no search on screen, a note says so.
  const mineNoteShown = mine && hits === null;
  // A role that cannot set it sees the switch, off-limits: a native switch cannot hold focus
  // while disabled, so the reason sits in the info button's tooltip beside it and in the
  // switch's own description.
  const recording = loggingEnabled !== null && (
    <span className="flex items-center gap-1">
      <Switch
        checked={loggingEnabled}
        onCheckedChange={toggleLogging}
        disabled={!canSetLogging}
        aria-describedby={loggingReason ? loggingWhyId : undefined}
        // "Record" on a phone, beside the title, so the switch keeps to the title's row; the
        // name stays whole.
        label={phone ? "Record" : "Record conversations"}
        aria-label="Record conversations"
        orientation="horizontal"
        dir="start"
      />
      <IconButton
        icon="info-in-circle"
        size="xs"
        label="About recording"
        tooltip={[loggingReason, RECORDING_OFF_ON, ownNamespace ? "" : `When on, it ${RECORDS_EVERYONE}`]
          .filter(Boolean)
          .join(" ")}
      />
      {loggingReason && (
        <span id={loggingWhyId} className="sr-only">
          {loggingReason}
        </span>
      )}
    </span>
  );

  return (
    <PageContainer>
      {/* The Record conversations switch is the namespace's setting, not a filter: it sits
          with the title. */}
      <PageHeader
        title="Conversations"
        description="Search conversations your agents recorded and open a thread to replay the exchange."
        actions={recording || undefined}
      >
        {/* The phone's top bar names the namespace; the title row keeps its action beside it. */}
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <SessionHandoff identity={identity} />
      {/* The search and the agent filter, in the bar that stays at the top as the threads
          scroll. */}
      <ListToolbar
        label="Search and filters"
        count={countShown && <span aria-busy={busy || loadingThreads || undefined}>{countShown}</span>}
      >
        <ListToolbarSearch>
          <DraftSearch
            key={searchBox}
            settle="enter"
            onSearch={(text) => {
              if (text) {
                setQ(text);
                void run(text);
              } else {
                clearSearch();
              }
            }}
            placeholder="Search transcripts"
            aria-label="Search conversation transcripts"
            aria-describedby={quotesHintId}
          />
        </ListToolbarSearch>
        {agentSelect("hidden w-48 shrink-0 sm:block")}
      </ListToolbar>
      {/* Under the bar, which keeps its one row for the search and the count: Only mine, how
          the box reads, and a phone's agent filter. */}
      <div className="-mt-1 mb-3 flex flex-wrap items-center gap-x-3 gap-y-2">
        <Checkbox
          label="Only mine"
          checked={mine}
          onCheckedChange={(checked) => pickMine(checked === true)}
          aria-describedby={mineNoteShown ? mineNoteId : undefined}
        />
        {mineNoteShown && (
          <span id={mineNoteId} className="text-xs text-text-muted">
            {MINE_SEARCH_ONLY}
          </span>
        )}
        {agentSelect("w-48 sm:hidden")}
        <span id={quotesHintId} className="text-xs text-text-muted">
          {QUOTES_HINT}
        </span>
      </div>

      {/* Always mounted, so a screen reader announces each change of its text. */}
      <p role="status" className="sr-only">
        {searchStatus}
      </p>
      {busy && (
        <LoadingSkeleton label="Searching transcripts">
          <Skeleton className="h-20 w-full" />
        </LoadingSkeleton>
      )}

      {!busy && searchError !== null && (
        <ListState kind="error" things="search results" error={searchError} onRetry={() => void run(q)} />
      )}

      {hits === null && searchError === null && (
        <SessionBriefsSection org={identity.org} namespace={identity.namespace} />
      )}
      {!busy && hits === null && searchError === null && threads === null && (
        <LoadingSkeleton label="Loading threads">
          <div className="space-y-2">
            <RowSkeleton />
            <RowSkeleton />
            <RowSkeleton />
          </div>
        </LoadingSkeleton>
      )}

      {!busy && hits === null && searchError === null && threads !== null && threadsError !== null && (
        <ListState
          kind="error"
          things="conversations"
          error={threadsError}
          onRetry={() => {
            setThreads(null);
            setThreadsError(null);
            setThreadsRetry((n) => n + 1);
          }}
        />
      )}

      {/* Not yet known whether recording is on: nothing, rather than a state its answer takes
          back. */}
      {!busy &&
        hits === null &&
        searchError === null &&
        threads !== null &&
        threads.length === 0 &&
        !threadsError &&
        (loggingEnabled !== null || loggingUnread) && (
          <ListState
            kind="empty"
            icon="chat"
            // Recording off: the turns Loom keeps for memories are still searchable, so the
            // page says so; the switch in the header keeps every turn, for a role that can set it.
            {...(loggingEnabled === false
              ? {
                  title: "No recorded conversations",
                  description: `Turns kept for memories can still be searched above.${
                    canSetLogging ? " To keep every turn, turn on Record conversations." : ""
                  }`,
                }
              : {
                  title: "No conversations yet in this namespace",
                  // A viewer's agent saves nothing here; a read that failed leaves whether
                  // recording is on unknown. Either way, no connect.
                  description: canWrite(roleHere)
                    ? "Conversations appear here when an agent connected to this namespace saves its chat turns, one thread per chat, while Record conversations is on."
                    : "Conversations appear here when someone with writer access connects an agent that saves its chat turns, one thread per chat, while Record conversations is on.",
                  ...(loggingEnabled === true && canWrite(roleHere) ? { connect: "primary" as const } : {}),
                })}
          />
        )}

      {!busy &&
        hits === null &&
        searchError === null &&
        threads !== null &&
        threads.length > 0 &&
        renderRecentThreads()}

      {!busy && answer?.lexical_truncated && <p className="mb-2 text-xs text-text-muted">{OLDER_NOT_SEARCHED}</p>}

      {!busy && hits !== null && hits.length === 0 && (
        <div className="space-y-6">
          <div>
            <ListState
              kind="filtered"
              things="conversations"
              filter={hitsFor.match(QUOTE_MARKS) ? hitsFor : `"${hitsFor}"`}
              onClear={() => {
                setSearchBox((n) => n + 1);
                clearSearch();
              }}
            />
            {/* The server's reason: nothing recorded, only the caller's own sessions read, … */}
            {answer?.empty_note && <p className="text-sm text-text-muted">{answer.empty_note}</p>}
          </div>
          {renderRecentThreads("Or, the most recent threads")}
        </div>
      )}

      {/* One row per thread: its name, then up to three of its matching turns. The row opens
          the turns around its first hit, and each line the turns around its own. A session
          kept only for memories has no thread to replay: its row says so. */}
      {!busy && groupedHits !== null && groupedHits.length > 0 && (
        <div ref={hitsNav} className="space-y-2">
          {groupedHits.map((g) => {
            const head = (
              <span className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span
                  data-untitled={g.title ? undefined : ""}
                  className="min-w-0 flex-1 truncate text-sm font-semibold text-text data-[untitled]:text-text-muted"
                >
                  {g.title || UNTITLED_THREAD}
                </span>
                {g.namespace !== identity.namespace && (
                  <span className="min-w-0 truncate font-mono text-xs text-text-muted">{g.namespace}</span>
                )}
                <span className="shrink-0 text-xs text-text-muted tabular">
                  {g.hits.length} match{g.hits.length === 1 ? "" : "es"} · <ListTime time={g.newest} quiet />
                </span>
              </span>
            );
            return (
              <ListRow
                key={g.key}
                data-thread-row=""
                data-focus-key={`hit:${g.key}`}
                trailing={
                  g.deletable && (
                    <RowMenu
                      name={g.title || UNTITLED_THREAD}
                      items={[
                        {
                          label: "Delete my session",
                          icon: "trash",
                          danger: true,
                          onSelect: () =>
                            void deleteSession(
                              { org: identity.org, namespace: g.namespace },
                              g.agent || "-",
                              g.thread_id,
                              g.title || UNTITLED_THREAD,
                            ).then((sent) => sent && afterDelete()),
                        },
                      ]}
                    />
                  )
                }
              >
                <button
                  type="button"
                  data-row-open=""
                  onClick={() => openHit(g, g.hits[0], false)}
                  className="list-row-open block w-full"
                >
                  {head}
                  {!g.recorded && <span className="block text-xs text-text-muted">{KEPT_ONLY}</span>}
                </button>
                <div className="mt-1 space-y-0.5">
                  {g.hits.slice(0, HIT_LINES).map((h, i) => (
                    <button
                      type="button"
                      key={`${h.ref ?? h.msg_id}-${i}`}
                      onClick={() => openHit(g, h, true)}
                      // The row's own hover is this tint already: a matching turn takes the full text colour.
                      className="list-row-control -mx-1 flex w-[calc(100%+0.5rem)] min-w-0 items-center gap-2 rounded px-1 py-0.5 text-left text-xs text-text-muted hover:text-text"
                    >
                      {/* Who said it; a previous build's hit names no one. */}
                      {h.said && (
                        <span className="inline-flex shrink-0">
                          <Badge text={speakerLabel(h.said, h.by)} state="neutral" size="sm" />
                        </span>
                      )}
                      {/* Spaces for the line's name ("You Are refunds… 3h ago"); the flex gap draws them. */}{" "}
                      <span className="min-w-0 flex-1 truncate">
                        {emphasize(truncate(h.content_excerpt || "", 280), emphasized)}
                      </span>{" "}
                      <span className="shrink-0">
                        <ListTime time={h.ts} quiet />
                      </span>
                    </button>
                  ))}
                </div>
              </ListRow>
            );
          })}
        </div>
      )}

      <ThreadReplayDialog
        identity={identity}
        thread={openThread}
        onClose={closeThreadDialog}
        onDeleted={() => {
          closeThreadDialog();
          afterDelete();
        }}
      />
      <TurnWindowDialog
        identity={identity}
        open={openTurns}
        onClose={closeTurnsDialog}
        onOpenThread={(thread) => {
          closeTurnsDialog();
          openThreadDialog(thread.thread_id, thread);
        }}
        onDeleted={() => {
          closeTurnsDialog();
          afterDelete();
        }}
      />
    </PageContainer>
  );
}
