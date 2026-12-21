import React, { Suspense, lazy, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import * as RadixPopover from "@radix-ui/react-popover";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Popover } from "@clickhouse/click-ui/Popover";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { SuggestedUse } from "./DisputeChip";
import {
  listMemories,
  browseNamespaces,
  listKnowledge,
  listProfile,
  searchMemory,
  type Identity,
  type MemoryListEntry,
  type MyNamespaceEntry,
  type BrowseEntry,
  type KnowledgeEntry,
  type ProfileEntry,
  type SearchHit,
} from "../api";
import { isCollectionName, withReached } from "../lib/namespace";
import { namesWriter, resolveSearchWriter, rowIdOf, type SearchWriter } from "../lib/memoriesSearch";
import { sharedMine } from "../lib/sharedReads";
import { savePick, useStore } from "../lib/state";
import { useAbortableEffect } from "../lib/hooks";
import { displayAgent, sentenceCase } from "../lib/format";
import { Loading, TagList } from "./ui";
import { toast, toastError } from "./Toast";
import { openAssistantSoon, useDock } from "../lib/assistantDock";
import { readsAsQuestion } from "../lib/readsAsQuestion";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { ASK_PLACEHOLDER, SEARCH_PLACEHOLDER, offersAsk } from "../lib/searchAsk";
import { MAX_MESSAGE_CHARS, pageContext, withContext } from "../views/assistant/pageContext";

// The answer card and the chat store it asks through: a chunk of their own, loaded once the
// card shows.
const loadSearchAnswer = () => import("../views/assistant/SearchAnswer");
const SearchAnswer = lazy(() => loadSearchAnswer().then((m) => ({ default: m.SearchAnswer })));

/** The memory group is server-side memory.search: a debounced call per settled query,
 *  aborted by the next keystroke. */
const MEMORY_TOP_K = 8;
const MEMORY_DEBOUNCE_MS = 200;
const MEMORY_MIN_CHARS = 2;
// The refusal names request fields the header has no control for; the Memories list's agent
// filter is the narrowing an operator can make here.
const SCOPE_TOO_LARGE_LINE = "This namespace is too large to search whole; filter the Memories list by agent.";

type HeaderHit = SearchHit & { inspectWriter?: SearchWriter };

interface NsRow {
  namespace: string;
  visibility: string;
  description: string;
  member_count?: number;
  joined: boolean;
}

/** The question asked from the box: its turn once it shows (null before), and whether
 *  another answer held the conversation (`busy`). */
interface CardAsk {
  question: string;
  turnId: string | null;
  busy: boolean;
}

/** `autoFocus`: the phone header hides this input behind a search button; when that
 *  button reveals it, focus lands here so the palette opens without a second tap.
 *
 *  A question is answered in place. The results list an 'Ask AI about "<text>"' option,
 *  with a visible Ask: after the results for keywords, first for text that reads as a
 *  question (lib/readsAsQuestion.ts) and holds no search filter (`tag:`, `namespace:`,
 *  `type:`). Choosing it asks through the assistant's chat store
 *  (views/assistant/SearchAnswer.tsx): the answer streams into the card on top, headed
 *  "Ask AI", whose one "Continue in chat" option opens the panel on the same conversation,
 *  and the results stay listed under it. Typing alone never asks. No Ask AI option where
 *  the chat is off, the token's claims or a reason other than the setup starting or failing
 *  block it, the namespace is not a memory namespace (a code, tracker or collection one),
 *  or the question is longer than one request carries. */
export function HeaderSearch({
  autoFocus = false,
  initialQuery = "",
}: {
  autoFocus?: boolean;
  initialQuery?: string;
} = {}) {
  const identity = useStore((s) => s.identity);
  const setIdentity = useStore((s) => s.setIdentity);
  const setView = useStore((s) => s.setView);
  const inspect = useStore((s) => s.inspect);
  const inspectProfile = useStore((s) => s.inspectProfile);
  const openDoc = useStore((s) => s.openDocument);
  const view = useStore((s) => s.view);
  const mine = useStore((s) => s.myNamespaces);
  const dockReason = useDock((s) => s.reason);
  const pageOff = useDock((s) => s.pageOff);

  // The draft typed into the placeholder before this body loaded; the box opens on it as
  // if typed here.
  const [q, setQ] = useState(initialQuery);
  const [open, setOpen] = useState(initialQuery.length > 0);
  // Three newest rows for the empty-state "Recent memories" group; the
  // memory group itself comes from memory.search below.
  const [recent, setRecent] = useState<MemoryListEntry[]>([]);
  const [hits, setHits] = useState<HeaderHit[]>([]);
  const [searching, setSearching] = useState(false);
  // The line saying why the memory search failed, shown in place of its hits; a new query
  // clears it.
  const [memoryError, setMemoryError] = useState<string | null>(null);
  const [docs, setDocs] = useState<KnowledgeEntry[]>([]);
  const [profileSections, setProfileSections] = useState<ProfileEntry[]>([]);
  // A row opens under the header's namespace, so the rows read in another are not this
  // one's to open: they go during render, before a click could open the old namespace's
  // key, document or profile section under the new one.
  const namespaceKey = identity ? `${identity.org}/${identity.namespace}` : "";
  const [rowsFor, setRowsFor] = useState(namespaceKey);
  if (rowsFor !== namespaceKey) {
    setRowsFor(namespaceKey);
    setRecent([]);
    setHits([]);
    setDocs([]);
    setProfileSections([]);
  }
  const [nsLists, setNsLists] = useState<{ mine: MyNamespaceEntry[]; browse: BrowseEntry[] }>({
    mine: [],
    browse: [],
  });
  const reached = useStore((s) => s.reachedNamespaces);
  // Once asked, the card leads the popover, above the listbox (a listbox holds options
  // alone), and the results stay under it; other text is another question.
  const [asked, setAsked] = useState<CardAsk | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const anchorRef = useRef<HTMLDivElement | null>(null);
  const listboxId = useId();
  const optionId = (i: number) => `${listboxId}-${i}`;

  // The catalog groups (docs, profile, recents; namespaces) load on the first
  // open per scope rather than on every namespace switch. A load that is cut short
  // (palette closed mid-flight) clears its stamp so the next open retries.
  const catalogFor = useRef<string | null>(null);
  const nsFor = useRef<string | null>(null);
  // The rows went with the namespace they were read in, so the next open reads again: a
  // switch away and back with the palette closed leaves no stamp for rows that are gone.
  useEffect(() => {
    catalogFor.current = null;
  }, [namespaceKey]);

  useAbortableEffect(
    (signal, live) => {
      if (!open || !identity) return;
      // No namespace picked: no documents, profile or memories to list (each op requires one).
      if (!identity.namespace) return;
      const key = `${identity.org}/${identity.namespace}`;
      if (catalogFor.current === key) return;
      catalogFor.current = key;
      const retry = () => {
        if (!live() && catalogFor.current === key) catalogFor.current = null;
      };
      listKnowledge({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((r) => {
          if (live()) setDocs(r.rows || []);
        })
        .catch(() => {
          retry();
          if (live()) setDocs([]);
        });
      listProfile(identity, { signal })
        .then((r) => {
          if (live()) setProfileSections(r.entries);
        })
        .catch(() => {
          retry();
          if (live()) setProfileSections([]);
        });
      listMemories(identity, 3, { signal })
        .then((r) => {
          if (live()) setRecent(r.entries);
        })
        .catch(() => {
          retry();
          if (live()) setRecent([]);
        });
    },
    [open, identity?.org, identity?.namespace],
  );

  useAbortableEffect(
    (signal, live) => {
      if (!open || !identity) return;
      const key = identity.org;
      if (nsFor.current === key) return;
      nsFor.current = key;
      Promise.all([
        sharedMine(identity.org).catch(() => [] as MyNamespaceEntry[]),
        browseNamespaces(identity.org, { limit: 100, signal }).catch(() => [] as BrowseEntry[]),
      ]).then(([listed, browse]) => {
        if (!live()) {
          if (nsFor.current === key) nsFor.current = null;
          return;
        }
        setNsLists({ mine: listed, browse });
      });
    },
    [open, identity?.org],
  );

  // Merged at render, so a reached namespace leaves Jump to once whoami loses the reach.
  const nsRows = useMemo(() => {
    // Repositories (kind = code) are not memory identities: they live in
    // the Repositories section and never appear as a namespace to switch
    // into or join from here. Nor does a collection: the Library opens it.
    const joined = withReached(nsLists.mine, reached).filter(
      (m) => m.kind !== "code" && !isCollectionName(m.namespace),
    );
    const browse = nsLists.browse.filter((b) => b.kind !== "code"); // the server lists no collection here
    const joinedSet = new Set(joined.map((m) => m.namespace));
    const all: NsRow[] = joined.map((m) => ({
      namespace: m.namespace,
      visibility: m.visibility || "private",
      description: m.description || "",
      joined: true,
    }));
    for (const b of browse) {
      if (joinedSet.has(b.namespace)) continue;
      all.push({
        namespace: b.namespace,
        visibility: "public",
        description: b.description || "",
        member_count: b.member_count,
        joined: false,
      });
    }
    return all;
  }, [nsLists, reached]);

  useEffect(() => {
    if (!autoFocus) return;
    inputRef.current?.focus();
    setOpen(true);
  }, [autoFocus]);

  // A view can ask the palette to open with a hint typed in ( the Setup checklist's "Find
  // it again" step). Honour it once, then clear.
  const paletteRequest = useStore((s) => s.paletteRequest);
  const clearPaletteRequest = useStore((s) => s.clearPaletteRequest);
  useEffect(() => {
    if (!paletteRequest) return;
    setQ(paletteRequest.hint);
    inputRef.current?.focus();
    inputRef.current?.select();
    setOpen(true);
    clearPaletteRequest();
  }, [paletteRequest, clearPaletteRequest]);

  // Count opens for the same checklist step, whichever way it opened.
  const notePaletteOpened = useStore((s) => s.notePaletteOpened);
  useEffect(() => {
    if (open) notePaletteOpened();
  }, [open, notePaletteOpened]);

  const parsed = useMemo(() => {
    const tokens = q.trim().split(/\s+/).filter(Boolean);
    const tags: string[] = [];
    const namespaces: string[] = [];
    const typeFilters: Array<"profile" | "memory" | "doc"> = [];
    const rest: string[] = [];
    for (const tok of tokens) {
      const mTag = /^tag:(.+)$/i.exec(tok);
      const mNs = /^namespace:(.+)$/i.exec(tok);
      const mType = /^type:(profile|memory|doc|document)$/i.exec(tok);
      if (mTag) tags.push(mTag[1].toLowerCase());
      else if (mNs) namespaces.push(mNs[1].toLowerCase());
      else if (mType) {
        const t = mType[1].toLowerCase();
        typeFilters.push(t === "profile" || t === "memory" ? t : "doc");
      } else rest.push(tok.toLowerCase());
    }
    return { tags, namespaces, typeFilters, rest, raw: q.trim() };
  }, [q]);

  const wantsType = (t: "profile" | "memory" | "doc") =>
    parsed.typeFilters.length === 0 || parsed.typeFilters.includes(t);
  const wantsNamespaces = parsed.namespaces.length > 0 || (parsed.typeFilters.length === 0 && parsed.raw.length > 0);

  const PER_GROUP_CAP = 5;

  const matchedNamespaces = useMemo(() => {
    if (!wantsNamespaces) return [];
    const needles = parsed.namespaces.length > 0 ? parsed.namespaces : [parsed.raw.toLowerCase()];
    if (needles.length === 0 || (needles.length === 1 && !needles[0])) return [];
    return nsRows.filter((r) =>
      needles.every((n) => r.namespace.toLowerCase().includes(n) || r.description.toLowerCase().includes(n)),
    );
  }, [nsRows, parsed, wantsNamespaces]);

  const matchedProfile = useMemo(() => {
    if (!wantsType("profile") || !parsed.raw) return [];
    return profileSections.filter((s) => {
      for (const text of parsed.rest) {
        if (!s.label.toLowerCase().includes(text) && !s.value.toLowerCase().includes(text)) return false;
      }
      // tag: doesn't apply to profile sections (no tags on profile).
      // Pure tag: queries shouldn't surface profile.
      if (parsed.rest.length === 0) return false;
      return true;
    });
  }, [profileSections, parsed]);

  // Memory group: server-side semantic search, the same leg the Memories bar
  // uses. Free text is the query; a pure `tag:` query searches the tag word
  // under the tag filter. Below MEMORY_MIN_CHARS nothing is sent.
  const memoryQuery = wantsType("memory") ? (parsed.rest.length > 0 ? parsed.rest : parsed.tags).join(" ") : "";
  const memoryTags = parsed.tags.join("\u0000");
  useAbortableEffect(
    (signal, live) => {
      setMemoryError(null);
      if (!identity?.namespace || memoryQuery.length < MEMORY_MIN_CHARS) {
        setHits([]);
        setSearching(false);
        return;
      }
      setSearching(true);
      const tags = memoryTags ? memoryTags.split("\u0000") : [];
      window.setTimeout(() => {
        if (!live()) return;
        searchMemory(identity, memoryQuery, { top_k: MEMORY_TOP_K, tags, signal })
          .then(async (r) => {
            if (!live()) return;
            const results = r.results || [];
            setHits(
              results.map((hit) => ({
                ...hit,
                inspectWriter: namesWriter(hit) && !hit.memory_key.startsWith("chunk:") ? hit : undefined,
              })),
            );
            setSearching(false);
            await Promise.all(
              results.map(async (hit, index) => {
                if (namesWriter(hit)) return;
                const writer = await resolveSearchWriter(identity, hit, signal);
                if (live() && writer) {
                  setHits((shown) => shown.map((row, i) => (i === index ? { ...row, inspectWriter: writer } : row)));
                }
              }),
            );
          })
          .catch((e) => {
            if (!live()) return;
            setHits([]);
            setMemoryError(
              e instanceof ApiError && e.code === "SCOPE_TOO_LARGE"
                ? SCOPE_TOO_LARGE_LINE
                : `Memory search failed: ${humanizeError(e, { bare: true, read: true })}`,
            );
          })
          .finally(() => {
            if (live()) setSearching(false);
          });
      }, MEMORY_DEBOUNCE_MS);
    },
    [identity?.org, identity?.namespace, identity?.agent, memoryQuery, memoryTags],
  );

  const matchedDocuments = useMemo(() => {
    if (!wantsType("doc") || !parsed.raw) return [];
    return docs.filter((d) => {
      if (parsed.tags.length > 0) {
        const tagsLower = (d.tags || []).map((t) => t.toLowerCase());
        for (const want of parsed.tags) {
          if (!tagsLower.some((t) => t.includes(want))) return false;
        }
      }
      const haystack = [d.title || "", d.original_filename || "", d.source_uri || "", d.description || ""]
        .join(" ")
        .toLowerCase();
      for (const text of parsed.rest) {
        if (!haystack.includes(text)) return false;
      }
      if (parsed.rest.length === 0 && parsed.tags.length === 0) return false;
      return true;
    });
  }, [docs, parsed]);

  const namespacesShown = matchedNamespaces.slice(0, 2);
  const profileShown = matchedProfile.slice(0, PER_GROUP_CAP);
  const memoryShown = q.length > 0 ? hits : [];
  // The empty box offers the newest memories and the profile as options of the same listbox.
  const recentShown = q.length === 0 ? recent.slice(0, 3) : [];
  const yourProfileShown = q.length === 0 ? profileSections.slice(0, 3) : [];
  const documentsShown = matchedDocuments.slice(0, PER_GROUP_CAP);

  // A namespace switch keeps the page: the view re-reads under the new namespace, and the
  // toast says what changed (a switch never also moves the person to another view). The
  // switch itself drops the URL keys that name an object of the namespace left. The toast
  // follows the identity this search asked for becoming the store's, not the request: a
  // page that holds unsent work asks first, and may keep its namespace. Another control's
  // switch to the same namespace sets an identity of its own, which is not said here.
  const switchingTo = useRef<Identity | null>(null);
  useEffect(() => {
    if (identity && switchingTo.current === identity) toast(`Switched to ${identity.namespace}`, "info");
    switchingTo.current = null;
  }, [identity]);
  const switchNs = (ns: string) => {
    if (!identity) return;
    const next = { ...identity, namespace: ns };
    switchingTo.current = next;
    setIdentity(next);
    savePick(ns);
    setOpen(false);
    setQ("");
  };

  // A row opens as the one written by its agent, user and session: another session's row of
  // the same key is not it. A listed row that names no writer (an older server) opens by key,
  // as before. A ranked hit opens only after its writer is known.
  const openMemory = (
    e: Pick<MemoryListEntry, "memory_key" | "agent" | "user_id" | "session_id"> & { namespace?: string },
  ) => {
    inspect(
      e.memory_key,
      namesWriter(e)
        ? {
            agent: e.agent,
            userId: e.user_id,
            sessionId: e.session_id,
            namespace: e.namespace || identity?.namespace,
            exact: true,
          }
        : { agent: e.agent || "" },
    );
    setOpen(false);
  };
  const openHit = (h: HeaderHit) => h.inspectWriter && openMemory({ memory_key: h.memory_key, ...h.inspectWriter });

  const openDocument = (d: KnowledgeEntry) => {
    openDoc(d.source_uri);
    setOpen(false);
    setQ("");
  };

  const openProfileSection = (label: string) => {
    inspectProfile(label);
    setOpen(false);
    setQ("");
  };

  const hasResults =
    namespacesShown.length > 0 || profileShown.length > 0 || memoryShown.length > 0 || documentsShown.length > 0;

  // offersAsk (lib/searchAsk.ts) is the placeholder's test too; a question longer than one
  // request carries, with its page line, gets no card: the route would refuse it.
  const fits = withContext(parsed.raw, pageContext(view, null, pageOff)).length <= MAX_MESSAGE_CHARS;
  const askable = fits && !!identity && offersAsk(dockReason, identity.namespace, mine);
  useEffect(() => {
    // Other text is another question: the card goes back to asking it (the answer before
    // goes on in the conversation).
    setAsked((a) => (a && a.question !== parsed.raw ? null : a));
  }, [parsed.raw]);
  // An answer asked about one namespace never shows under another.
  useEffect(() => {
    setAsked(null);
  }, [identity?.namespace]);
  // Text with a search filter (tag:, namespace:, type:) is a search: its Ask AI option
  // comes after the results, as for keywords.
  const filtered = parsed.tags.length > 0 || parsed.namespaces.length > 0 || parsed.typeFilters.length > 0;
  const cardShown = parsed.raw.length > 0 && !!asked;
  const askRowShown = askable && parsed.raw.length > 0 && !asked;
  // A question leads with the option that asks it; keywords stay results-first.
  const askRowFirst = askRowShown && !filtered && readsAsQuestion(q);
  // After keywords the option waits for the memory search: until its results land, the
  // option would be the highlighted top row, and Enter would ask instead of opening a
  // result.
  const memoryPending = searching && memoryQuery.length >= MEMORY_MIN_CHARS;
  const askRowLast = askRowShown && !askRowFirst && !memoryPending;
  useEffect(() => {
    // A preload: a chunk that fails to load is said when the question is asked.
    if (askRowFirst) loadSearchAnswer().catch(() => undefined);
  }, [askRowFirst]);
  const onGone = useCallback(() => setAsked(null), []);

  // Flat activation list for ↑↓ keyboard nav.
  type Activation =
    | { kind: "continue" }
    | { kind: "askRow" }
    | { kind: "recent"; mem: MemoryListEntry }
    | { kind: "ns"; ns: NsRow }
    | { kind: "profile"; section: ProfileEntry }
    | { kind: "mem"; mem: HeaderHit }
    | { kind: "doc"; doc: KnowledgeEntry };
  const activations: Activation[] = useMemo(
    () => [
      ...(cardShown ? [{ kind: "continue" as const }] : []),
      ...(askRowFirst ? [{ kind: "askRow" as const }] : []),
      ...recentShown.map((mem) => ({ kind: "recent" as const, mem })),
      ...yourProfileShown.map((section) => ({ kind: "profile" as const, section })),
      ...namespacesShown.map((ns) => ({ kind: "ns" as const, ns })),
      ...profileShown.map((section) => ({ kind: "profile" as const, section })),
      ...memoryShown.map((mem) => ({ kind: "mem" as const, mem })),
      ...documentsShown.map((doc) => ({ kind: "doc" as const, doc })),
      ...(askRowLast ? [{ kind: "askRow" as const }] : []),
    ],
    [
      cardShown,
      askRowFirst,
      recentShown,
      yourProfileShown,
      namespacesShown,
      profileShown,
      memoryShown,
      documentsShown,
      askRowLast,
    ],
  );

  // A query highlights its top hit, so Enter opens it; the empty box highlights nothing
  // until ↓ moves into it. Each open starts over.
  const [activeIdx, setActiveIdx] = useState(-1);
  // Whether the pointer made the active option: Click UI's menus tint a hovered item and
  // ring only the item the keys moved to.
  const [byPointer, setByPointer] = useState(false);
  useEffect(() => {
    if (open) setActiveIdx(q ? 0 : -1);
  }, [q, open]);

  const popoverOpen = open && (parsed.raw.length > 0 || q.length === 0);
  const listboxShown = popoverOpen && activations.length > 0;
  // The highlighted option stays in view of the scrolling popover as ↑↓ move it.
  useEffect(() => {
    if (listboxShown) document.getElementById(`${listboxId}-${activeIdx}`)?.scrollIntoView?.({ block: "nearest" });
  }, [listboxShown, listboxId, activeIdx]);

  // Set from the first Enter until the card's chunk has loaded (or failed to): a second
  // Enter meanwhile asks nothing.
  const asking = useRef(false);
  // The field's text now: text typed while the chunk loads is another question, and the one
  // the Enter was for is not asked.
  const raw = useRef(parsed.raw);
  raw.current = parsed.raw;
  /** Ask the card's question; resolves once it is on its way (or found busy). The card
   *  shows it asked only from then: before, nothing answers it, which the card reads as a
   *  question not asked. */
  const askQuestion = () => {
    const question = parsed.raw;
    if (asking.current) return Promise.resolve();
    asking.current = true;
    return loadSearchAnswer()
      .then((m) => {
        if (raw.current !== question) return;
        // The turn can show before the ask returns (no Locks API): its id is kept here too.
        let shown: string | null = null;
        const sent = m.askFromSearch(question, (turnId) => {
          shown = turnId;
          setAsked((a) => (a && a.question === question ? { ...a, turnId } : a));
        });
        setAsked({ question, turnId: shown, busy: !sent });
        // The card's Continue in chat is the first option now.
        setActiveIdx(0);
      })
      .catch((e: unknown) => toastError("Couldn't ask AI", e, { read: true }))
      .finally(() => {
        asking.current = false;
      });
  };

  /** Continue in chat: the panel opens on the conversation, the popover closes. A question
   *  the store could not ask is in the panel's field (views/assistant/SearchAnswer.tsx,
   *  chatStore.ts). */
  const continueInChat = () => {
    setOpen(false);
    openAssistantSoon();
  };

  const activate = (i: number) => {
    const a = activations[i];
    if (!a) return;
    if (a.kind === "continue") continueInChat();
    else if (a.kind === "askRow") void askQuestion();
    else if (a.kind === "recent") openMemory(a.mem);
    else if (a.kind === "ns") switchNs(a.ns.namespace);
    else if (a.kind === "profile") openProfileSection(a.section.label);
    else if (a.kind === "mem") openHit(a.mem);
    else if (a.kind === "doc") openDocument(a.doc);
  };

  const onInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Escape") {
      setOpen(false);
      return;
    }
    if (activations.length === 0) return;
    if (!popoverOpen) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setOpen(true);
      }
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setByPointer(false);
      setActiveIdx((i) => Math.min(activations.length - 1, i + 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setByPointer(false);
      setActiveIdx((i) => Math.max(0, i - 1));
    } else if (e.key === "Enter") {
      e.preventDefault();
      activate(activeIdx);
    }
  };

  // Index offsets for activeIdx → row mapping.
  const offAskFirst = cardShown ? 1 : 0;
  const offRecent = offAskFirst + (askRowFirst ? 1 : 0);
  const offYourProfile = offRecent + recentShown.length;
  const offNs = offYourProfile + yourProfileShown.length;
  const offProfile = offNs + namespacesShown.length;
  const offMem = offProfile + profileShown.length;
  const offDoc = offMem + memoryShown.length;
  const offAskRow = offDoc + documentsShown.length;

  // The attributes every option row shares; the input names the highlighted one.
  const optionProps = (idx: number) => ({
    id: optionId(idx),
    role: "option",
    "aria-selected": idx === activeIdx,
    "data-by-keys": idx === activeIdx && !byPointer ? "" : undefined,
    tabIndex: -1,
    onMouseEnter: () => {
      setByPointer(true);
      setActiveIdx(idx);
    },
    className: OPTION_CLASS,
  });

  // What the results add up to, or that nothing matches: above the results, or, while the
  // card leads the popover, after the listbox.
  const status = (
    <>
      {/* With Ask AI offered, a miss is no dead end: no "No matches" or filter tips. */}
      {q.length > 0 && memoryError && <div className="pb-1.5 text-xs text-text-muted">{memoryError}</div>}
      {q.length > 0 &&
        !hasResults &&
        !memoryError &&
        (memoryPending ? <Searching /> : !cardShown && !askRowShown && <NoResults q={q} />)}

      {hasResults && (
        <div className="pb-1.5 text-xs text-text-muted flex items-center justify-between">
          <span>
            {[
              matchedNamespaces.length > 0 &&
                `${matchedNamespaces.length} namespace${matchedNamespaces.length === 1 ? "" : "s"}`,
              matchedProfile.length > 0 &&
                `${matchedProfile.length} profile section${matchedProfile.length === 1 ? "" : "s"}`,
              matchedDocuments.length > 0 &&
                `${matchedDocuments.length} document${matchedDocuments.length === 1 ? "" : "s"}`,
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </div>
      )}
    </>
  );

  // The 'Ask AI about "<text>"' option, at `idx`: choosing it (a click, or Enter while it
  // is highlighted) asks, and its Ask says so.
  const askOption = (idx: number, className: string) => (
    <OptionGroup id={`${listboxId}-ask`} icon="sparkle" label="Ask AI" className={className}>
      <button
        type="button"
        {...optionProps(idx)}
        aria-label={`Ask AI about "${parsed.raw}"`}
        onClick={() => {
          activate(idx);
          inputRef.current?.focus();
        }}
      >
        <div className="flex items-center gap-2 min-w-0">
          <Icon name="sparkle" size="sm" aria-hidden="true" className="shrink-0" />
          <span className="text-sm truncate">{`Ask AI about "${parsed.raw}"`}</span>
          <span className="search-ask ml-auto shrink-0" aria-hidden="true">
            Ask
          </span>
        </div>
      </button>
    </OptionGroup>
  );

  // Radix counts the anchor as outside the panel, so the focus that opens the panel (or a
  // click back into the field) would close it again at once.
  const keepOpenFromAnchor = (e: Event) => {
    if (e.target instanceof Node && anchorRef.current?.contains(e.target)) e.preventDefault();
  };

  return (
    <Popover open={popoverOpen} onOpenChange={setOpen}>
      <RadixPopover.Anchor asChild>
        <div ref={anchorRef} className="relative w-full">
          <SearchField
            ref={inputRef}
            value={q}
            onChange={(v) => {
              setQ(v);
              setOpen(true);
            }}
            onFocus={() => setOpen(true)}
            // A combobox's popup closes when focus leaves for another control. Radix's
            // outside-focus check can miss a Tab that lands while the panel is still
            // mounting, which left it open (and its focus guards in the tab order).
            onBlur={(e) => {
              const to = e.relatedTarget;
              if (
                to instanceof Element &&
                !anchorRef.current?.contains(to) &&
                !to.closest("[data-header-search-panel]")
              )
                setOpen(false);
            }}
            // After Escape or a pick the field keeps focus, so only a click reopens it.
            onClick={() => setOpen(true)}
            onKeyDown={onInputKeyDown}
            placeholder={askable ? ASK_PLACEHOLDER : SEARCH_PLACEHOLDER}
            aria-label="Search Loom"
            // WAI-ARIA combobox with a listbox popup: focus stays in the input and
            // aria-activedescendant names the highlighted option.
            role="combobox"
            aria-autocomplete="list"
            aria-expanded={listboxShown}
            aria-controls={listboxId}
            aria-activedescendant={listboxShown && activations[activeIdx] ? optionId(activeIdx) : undefined}
          />
        </div>
      </RadixPopover.Anchor>
      <Popover.Content
        align="start"
        aria-label="Search results"
        data-header-search-panel=""
        onOpenAutoFocus={(e) => e.preventDefault()}
        onInteractOutside={keepOpenFromAnchor}
        className="w-(--radix-popover-trigger-width) max-h-[70vh] overflow-y-auto"
      >
        {asked && (
          <Suspense fallback={<p className="text-sm text-text-muted pb-2">Answering…</p>}>
            <SearchAnswer turnId={asked.turnId} busy={asked.busy} onGone={onGone} />
          </Suspense>
        )}

        {!cardShown && status}

        {activations.length > 0 && (
          <div id={listboxId} role="listbox" aria-label="Search results">
            {cardShown && (
              // The card's one action, an option so Enter and the arrows reach it as they
              // reach the results under it; drawn as Click UI's button, spanning the card
              // on a phone.
              // biome-ignore lint/a11y/useSemanticElements: an option group inside a listbox, not form controls, so not a fieldset
              <div role="group" aria-label="Ask AI" className="pb-2">
                <Button
                  type="secondary"
                  htmlType="button"
                  iconRight="arrow-right"
                  {...optionProps(0)}
                  className="search-continue max-sm:w-full"
                  onClick={() => activate(0)}
                >
                  Continue in chat
                </Button>
              </div>
            )}

            {askRowFirst && askOption(offAskFirst, "mb-1")}

            {recentShown.length > 0 && (
              <OptionGroup id={`${listboxId}-recent`} icon="clock" label="Recent memories">
                {recentShown.map((e, i) => (
                  <button
                    type="button"
                    key={namesWriter(e) ? rowIdOf(identity?.namespace ?? "", e) : offRecent + i}
                    {...optionProps(offRecent + i)}
                    onClick={() => openMemory(e)}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <TypeIcon kind="memory" />
                      <span className="font-mono text-sm truncate">{e.memory_key}</span>
                    </div>
                  </button>
                ))}
              </OptionGroup>
            )}

            {yourProfileShown.length > 0 && (
              <OptionGroup id={`${listboxId}-you`} icon="user" label="Your profile" className="mt-1">
                {yourProfileShown.map((s, i) => (
                  <button
                    type="button"
                    key={s.label}
                    {...optionProps(offYourProfile + i)}
                    onClick={() => openProfileSection(s.label)}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <TypeIcon kind="profile" />
                      <span className="font-mono text-sm truncate">{s.label}</span>
                    </div>
                  </button>
                ))}
              </OptionGroup>
            )}

            {namespacesShown.length > 0 && (
              <OptionGroup id={`${listboxId}-ns`} icon="folder-closed" label="Jump to" className="mb-1">
                {namespacesShown.map((r, i) => {
                  const idx = offNs + i;
                  return (
                    // A button, not a link: the switch keeps the page it is made on.
                    <button type="button" key={r.namespace} {...optionProps(idx)} onClick={() => switchNs(r.namespace)}>
                      <div className="flex items-center gap-2">
                        <TypeIcon kind="namespace" />
                        <span className="font-mono text-sm">{r.namespace}</span>
                        <Badge text={sentenceCase(r.visibility)} size="sm" state="neutral" />
                        {!r.joined && <span className="text-xs text-text-muted">not joined</span>}
                      </div>
                      {r.description && (
                        <div className="pl-6 text-xs text-text-muted mt-0.5 truncate">{r.description}</div>
                      )}
                    </button>
                  );
                })}
              </OptionGroup>
            )}

            {profileShown.length > 0 && (
              <OptionGroup id={`${listboxId}-profile`} icon="user" label="Profile">
                {profileShown.map((s, i) => {
                  const idx = offProfile + i;
                  return (
                    <button
                      type="button"
                      key={s.label}
                      {...optionProps(idx)}
                      onClick={() => openProfileSection(s.label)}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <TypeIcon kind="profile" />
                        <span className="font-mono text-sm truncate">{s.label}</span>
                      </div>
                      <div className="pl-6 text-xs text-text-muted mt-0.5 truncate">{truncateForRow(s.value)}</div>
                    </button>
                  );
                })}
              </OptionGroup>
            )}

            {memoryShown.length > 0 && (
              <OptionGroup id={`${listboxId}-mem`} icon="search" label="Best matches">
                {memoryShown.map((e, i) => {
                  const idx = offMem + i;
                  return (
                    <button
                      type="button"
                      key={namesWriter(e) ? rowIdOf(identity?.namespace ?? "", e) : idx}
                      {...optionProps(idx)}
                      aria-disabled={!e.inspectWriter || undefined}
                      onClick={() => openHit(e)}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <TypeIcon kind="memory" />
                        <span className="font-mono text-sm truncate">{e.memory_key}</span>
                      </div>
                      {/* Rows are per key and agent: the agent tells two of one key apart. */}
                      <div className="pl-6 text-xs text-text-muted mt-0.5 truncate">
                        {e.agent ? `${displayAgent(e.agent)} · ` : ""}
                        {e.content_excerpt || "(empty)"}
                      </div>
                      <SuggestedUse hit={e} />
                      {!e.inspectWriter && <div className="pl-6 text-xs text-text-muted">Preview only</div>}
                    </button>
                  );
                })}
              </OptionGroup>
            )}

            {documentsShown.length > 0 && (
              <OptionGroup id={`${listboxId}-doc`} icon="document" label="Documents">
                {documentsShown.map((d, i) => {
                  const idx = offDoc + i;
                  const label = d.title || d.original_filename || d.source_uri;
                  return (
                    <button type="button" key={d.source_uri} {...optionProps(idx)} onClick={() => openDocument(d)}>
                      <div className="flex items-center gap-2 min-w-0">
                        <TypeIcon kind="document" />
                        <span className={`truncate text-sm ${d.title ? "" : "font-mono"}`}>{label}</span>
                        {/* At most three, so no "+N" with a tooltip sits inside the option. */}
                        <TagList tags={(d.tags || []).slice(0, 3)} className="shrink-0" />
                      </div>
                      <div className="pl-6 text-xs text-text-muted mt-0.5 truncate">
                        {d.chunk_count} chunk{d.chunk_count === 1 ? "" : "s"}
                        {d.description ? ` · ${d.description}` : ""}
                      </div>
                    </button>
                  );
                })}
              </OptionGroup>
            )}

            {askRowLast && askOption(offAskRow, "mt-1")}
          </div>
        )}

        {cardShown && status}

        {q.length === 0 && <SyntaxHelp />}

        {/* Links to the full views sit after the listbox: they are not options. */}
        {hasResults && (
          <div className="mt-1">
            <MoreLink
              shown={profileShown.length}
              total={matchedProfile.length}
              label="profile section"
              onClick={() => {
                setView("profile");
                setOpen(false);
              }}
            />
            {memoryShown.length > 0 && (
              <Button
                type="empty"
                htmlType="button"
                align="left"
                fillWidth
                iconRight="arrow-right"
                onClick={() => {
                  setView("memories");
                  setOpen(false);
                }}
              >
                Search all memories
              </Button>
            )}
            <MoreLink
              shown={documentsShown.length}
              total={matchedDocuments.length}
              label="document"
              onClick={() => {
                // The header's namespace's documents, which the search listed: not a
                // collection the Library may be showing.
                useStore.getState().navigate("knowledge", { query: {} });
                setOpen(false);
              }}
            />
          </div>
        )}
      </Popover.Content>
    </Popover>
  );
}

function GroupHeader({ icon, label, id }: { icon: IconName; label: string; id?: string }) {
  return (
    <div id={id} role={id ? "presentation" : undefined} className="section-label py-1 flex items-center gap-1">
      <Icon name={icon} size="xs" aria-hidden="true" /> {label}
    </div>
  );
}

/** One labelled group of options inside the results listbox. */
function OptionGroup({
  id,
  icon,
  label,
  className,
  children,
}: {
  id: string;
  icon: IconName;
  label: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    // biome-ignore lint/a11y/useSemanticElements: an option group inside a listbox, not form controls, so not a fieldset
    <div role="group" aria-labelledby={id} className={className}>
      <GroupHeader id={id} icon={icon} label={label} />
      {children}
    </div>
  );
}

/** A result's type, as the 16 px icon the sidebar gives it (Memories is the clock), not a
 *  coloured badge on every row; "Best matches" and "Recent memories" differ by their
 *  heading icons. */
const TYPE_ICONS: Record<"namespace" | "profile" | "memory" | "document", IconName> = {
  namespace: "folder-closed",
  profile: "user",
  memory: "clock",
  document: "document",
};
function TypeIcon({ kind }: { kind: keyof typeof TYPE_ICONS }) {
  return (
    <Icon name={TYPE_ICONS[kind]} size="sm" color="var(--color-text-muted)" aria-hidden="true" className="shrink-0" />
  );
}

function MoreLink({
  shown,
  total,
  label,
  pluralLabel,
  onClick,
}: {
  shown: number;
  total: number;
  label: string;
  pluralLabel?: string;
  onClick: () => void;
}) {
  if (total <= shown) return null;
  const extra = total - shown;
  const word = extra === 1 ? label : pluralLabel || `${label}s`;
  return (
    <Button type="empty" htmlType="button" align="left" fillWidth iconRight="arrow-right" onClick={onClick}>
      {`+${extra} more ${word}`}
    </Button>
  );
}

/** A result row bleeds into the popover's padding so its hover fill spans the width. */
const ROW_BLEED = "block text-left -mx-2 w-[calc(100%+1rem)] px-2 rounded-sm cursor-pointer";

// Focus stays in the field (aria-activedescendant), so the ring on the option the keys moved
// to is the only focus indicator: Click UI's outline colour, inset, over the menu tint. An
// option the pointer is on takes the tint alone. `data-by-keys` marks the keys' option.
const OPTION_CLASS = `${ROW_BLEED} py-2 no-underline hover:no-underline text-text aria-selected:bg-surface-2 data-[by-keys]:ring-2 data-[by-keys]:ring-inset data-[by-keys]:ring-focus`;

/** The query syntax, under the empty box's options. */
function SyntaxHelp() {
  return (
    <div>
      <div className="section-label pt-2 pb-1 border-t border-border mt-2">Syntax</div>
      <div className="pb-1 space-y-1 text-xs text-text-muted">
        <div className="flex items-baseline gap-2">
          <code className="code-inline">coffee</code>
          <span>match across profile, memories, documents</span>
        </div>
        <div className="flex items-baseline gap-2">
          <code className="code-inline">tag:work</code>
          <span>memories + documents tagged work (partial OK)</span>
        </div>
        <div className="flex items-baseline gap-2">
          <code className="code-inline">namespace:qa</code>
          <span>jump to a namespace</span>
        </div>
        <div className="flex items-baseline gap-2">
          <code className="code-inline">type:profile|memory|doc</code>
          <span>constrain to one content type</span>
        </div>
      </div>
    </div>
  );
}

function Searching() {
  return <Loading label="Loading results" />;
}

function NoResults({ q }: { q: string }) {
  return (
    <div className="py-5 text-sm text-text-muted text-center">
      <div>
        No matches for <span className="font-mono text-text">{q}</span>
      </div>
      <div className="text-xs text-text-muted mt-1.5">
        Try <code className="code-inline">tag:</code>, <code className="code-inline">namespace:</code>, or{" "}
        <code className="code-inline">type:</code>.
      </div>
    </div>
  );
}

function truncateForRow(s: string): string {
  const flat = s.replace(/\s+/g, " ").trim();
  if (flat.length <= 80) return flat;
  return flat.slice(0, 80) + "…";
}
