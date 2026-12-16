// The assistant panel's shell state, which every page pays for: whether the panel is open,
// how wide, the mode the window gives it, the launcher's marks, the question being typed,
// and a reason the assistant cannot answer when one is known. What the panel does (open,
// close, expand, the phone sheet's history entry, the inert) loads with it
// (./assistantDockRuntime.ts); the chat and its stored conversations are its body's chunk
// (views/assistant/Dock.tsx). It opens from the header's Ask AI button, beside the search
// field at every width (layout/AssistantLauncher.tsx), and from the search's answer card.
//
// One panel element serves every mode, and only its position, the trap and the page's
// inert change between them, so a resize keeps the focus and the draft:
//   push     beside <main> from PUSH_MIN px, <main> keeping at least PAGE_MIN; non-modal.
//   overlay  over the page at the right, full height, a scrim and the page inert; modal.
//   sheet    below PHONE_MIN px wide, full screen with a history entry of its own; modal.
//   expanded a window over the page from EXPAND_MIN px, anchored at the right; modal. It
//            changes neither the address nor the history, and a reload never restores it.
import { create } from "zustand";
import { INDEX_KEY, PANEL_KEY } from "./assistantStorage";
import { patchEntry } from "./place";
import { pathnameView, sheetEntry, urlParam, useStore, type View } from "./state";
import type { AssistantReason } from "./assistantLayout";

/** The thing "Ask about this" names for the next question: a memory, a document or a
 *  Recall result, on the page and in the namespace it was asked from. */
export interface AskItem {
  view: View;
  org: string;
  namespace: string;
  /** The chip's words after the page ("key user/pref/lang"). */
  chip: string;
  /** The context line's words after the page, which the agent's tools can read: an
   *  identifier (a key, a source URI) written exactly (`exact`), free text (an agent, a
   *  title, a query) clipped and quoted (`quoted`, both in components/AskAboutThis.tsx). */
  line: string;
}

export interface DockState {
  open: boolean;
  /** The panel has opened in this tab: its element and its chunk stay from then on. */
  mounted: boolean;
  prefWidth: number;
  viewport: number;
  collapsed: boolean;
  /** The session ended (the card over the page): a modal panel steps aside for it. */
  expired: boolean;
  /** An answer is streaming. */
  working: boolean;
  /** An answer finished while the panel was closed, not seen yet. */
  unread: boolean;
  /** The question being typed: the panel's, kept across modes and conversations. */
  draft: string;
  /** A reason the assistant cannot answer, from the token's claims, the readiness read or
   *  the chat route's refusal; null when none is known. Never stored. */
  reason: AssistantReason | null;
  /** The launcher tooltip's few words for it. */
  reasonShort: string;
  /** The panel's question field takes the focus once it has drawn. */
  focusField: boolean;
  /** The item "Ask about this" set for the next question; it goes with the page chip. */
  item: AskItem | null;
  /** The person removed the page chip: the next question says nothing about the page. */
  pageOff: boolean;
  /** Bumped by each "Ask about this", so the panel's body can act on it once. */
  askSeq: number;
  // Set only once the panel's behaviour loads (absent reads as false or 0), so the shell
  // carries no default for them.
  /** The open panel is the window over the page; only ever set while open. */
  expanded?: boolean;
  /** Expand found the panel beside the page: <main> keeps a spacer of its width under the
   *  window, so the page does not reflow. */
  expandedFromPush?: boolean;
  /** The panel slides in: it appeared from closed over the page (overlay, sheet, window). */
  entering?: boolean;
  /** Bumped by the Memories page's Insights button: the panel opens on the starters. */
  startersSeq?: number;
  /** History shows in place of the chat (the header's History button, pressed). */
  history?: boolean;
  /** Bumped by the header's New chat, so the panel's body starts one once. */
  newChatSeq?: number;
  /** The audit's card is read too (an old link to the Memories Insights tab), nothing asked. */
  startersAudit?: boolean;
  /** The turn the header search's answer card shows: that answer's end is seen there, so it
   *  is said as complete and never marked unread (views/assistant/SearchAnswer.tsx). */
  answerShown?: string;
}

/** Whether this deployment's chat is off (the server's boot snippet): the panel is its
 *  starters, Loom's own reads, and nothing asks the chat's model; the tune card's entity
 *  type drafts, which an admin turns on, still call the namespace's extraction model. A
 *  missing flag reads as on. */
export function chatOff(): boolean {
  return window.__LOOM_ASSISTANT === false;
}

/** A reason, or a readiness check, that the assistant cannot answer while its
 *  configuration fails or its token state is out of date. The open panel reads readiness
 *  again until it clears; the header search keeps its answer card. Here, not beside
 *  AssistantReason (./assistantLayout.ts), because the header's placeholder asks it from
 *  the shell. */
export const settingUp = (k?: AssistantReason["kind"] | "ready"): k is "failing" | "token_state" =>
  k === "failing" || k === "token_state";

// Chat off is known from the first paint; the token's claims are read when the panel's
// behaviour loads, and the rest when it opens.
const seed: AssistantReason | null = chatOff() ? { kind: "not_configured" } : null;

export const useDock = create<DockState>(() => ({
  open: false,
  mounted: false,
  // PANEL_DEFAULT (./assistantLayout.ts); the stored preference replaces it as the panel loads.
  prefWidth: 420,
  viewport: 1280,
  collapsed: false,
  expired: false,
  working: false,
  unread: false,
  draft: "",
  reason: seed,
  reasonShort: seed ? "chat not set up" : "",
  focusField: false,
  item: null,
  pageOff: false,
  askSeq: 0,
}));

// An old link to the Memories page's Insights tab (`?section=insights`): the boot's address
// leaves the key out, and the panel opens on the audit card once the shell has drawn.
let insightsLink = pathnameView() === "memories" && urlParam("section") === "insights";

/** The address is /assistant (or `?view=assistant`): a bookmarked address, no view. */
export function assistantAddress(): boolean {
  return /^\/assistant\/?$/.test(window.location.pathname) || urlParam("view") === "assistant";
}
// Read before the boot replaces it with the landing page's.
let assistantLink = assistantAddress();

type Runtime = typeof import("./assistantDockRuntime");
let runtime: Runtime | null = null;
let loading: Promise<Runtime> | null = null;

/** The panel's behaviour, loaded once (it wires itself up as it loads). */
export function loadDockRuntime(): Promise<Runtime> {
  loading ??= import("./assistantDockRuntime").then((m) => {
    if (!runtime) m.installDock();
    runtime = m;
    return m;
  });
  return loading;
}

/** The Ask AI button: open the panel, or close it. */
export function toggleAssistantSoon(): void {
  void loadDockRuntime().then((m) => m.toggleAssistant());
}

/** "Go to Ask AI" and the search card's Continue: open the panel, or focus it. */
export function openAssistantSoon(): void {
  void loadDockRuntime().then((m) => m.openAssistant());
}

/** Back or Forward: the panel's say, before App restores the entry's place. True when the
 *  entry left was the phone sheet's, whose arrival restores nothing. An entry of a sheet a
 *  page opened before a reload opens it again once the panel has loaded. */
export function assistantPopstate(state: unknown): boolean {
  if (runtime) return runtime.assistantPopstate(state).leftSheet;
  if (state && typeof state === "object" && (state as Record<string, unknown>).loomSheet === true)
    void loadDockRuntime().then((m) => m.assistantPopstate(state));
  return false;
}

/** The shell has drawn. A page loaded on the sheet's entry (a reload) shows no sheet: the
 *  entry is the page's. The panel's behaviour loads now when the panel was left open (it
 *  reopens where it would push) or the browser holds conversations (another person's are
 *  deleted as this one signs in); an /assistant address opens it over the landing page. */
export function bootDock(): void {
  if (sheetEntry()) patchEntry({ loomSheet: null });
  useDock.setState({ viewport: window.innerWidth, collapsed: useStore.getState().sidebarCollapsed });
  let wanted = false;
  try {
    wanted = /"open":true/.test(localStorage.getItem(PANEL_KEY) || "") || localStorage.getItem(INDEX_KEY) !== null;
  } catch {
    /* storage refused: nothing stored */
  }
  if (insightsLink) {
    insightsLink = false;
    void loadDockRuntime().then((m) => m.openStarters(true));
  } else if (assistantLink) {
    assistantLink = false;
    void loadDockRuntime().then((m) => m.openFromAssistantAddress(false));
  } else if (wanted) void loadDockRuntime().then((m) => m.restorePanel());
}
