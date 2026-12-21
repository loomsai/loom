/**
 * tracker sources — the record facet of a repository card.
 *
 * A tracker source is a database read live: issues, PRs, checks,
 * incidents. Its namespaces are what a person joins, through the same
 * `namespace.join` a repository's branches use, with the same standing words. A tracker
 * namespace is not a card of its own: it is the "Issues & PRs" facet of the repository
 * card its `repos[]` names (`lib/repositoryCard.ts`, `views/RepositoryCard.tsx`). This
 * module keeps what is specific to the source: the one read of `tracker.source.list` (on
 * a server without it, one stated line, never an error banner), the actions on a record
 * namespace (join, request, withdraw, leave through `lib/joinActions.ts`; Open = the
 * picker on that namespace and the Graph view in Patterns mode), and the diagnostics a
 * maintainer reads in the card's Details disclosure.
 *
 * The tracker ops reach the page — Register from a repository card's maintainer panel, and
 * in the Trackers list Check now for any caller of a registry source and Edit mapping /
 * Rotate / Retire for its admin (`canAdminister`). The dialogs load on first open.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { savePick, useStore } from "../lib/state";
import { patchEntry } from "../lib/place";
import { useAbortableEffect } from "../lib/hooks";
import { humanizeError } from "../lib/errorWords";
import { forgetSavedNamespace, getSavedNamespace, listTrackerSources, listMine, setSavedNamespace } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { joinTarget, withdrawTarget, leaveTarget, type JoinTarget } from "../lib/joinActions";
import { isOpAbsent } from "../lib/opAbsent";
import {
  FEED_NOT_REPORTED,
  feedErrorText,
  feedProviderLabel,
  FILLED_BY_LABEL,
  LAST_FEED_ERROR_LABEL,
  LAST_FILLED_LABEL,
  namespaceLabel,
  namespaceState,
  operatorOwned,
  sortSources,
  templatesLine,
  trackerAnchor,
  trackerStatus,
  type TrackerSource,
  type TrackerSourceNamespace,
} from "../lib/trackerSources";

import { MetaList, MetaRow, Summary, TextClamp } from "../components/ui";
import { ListTime } from "../components/ui/ListTime";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { RECORD_NOUN } from "../lib/repositoryCard";

export const TRACKER_SOURCES_ABSENT = "Trackers are not available on this deployment yet.";

/** The reader-grant sentence for a restricted namespace, said for a record. */
const PRIVATE_SOURCE_SENTENCE =
  "Private tracker. Request access asks its maintainers; you read nothing until one approves. One approval covers you as a person: every token minted for you, and the service accounts you create, read it without naming it.";

// One empty list, so a page that memoises on `sources` sees the same one each render.
const NO_SOURCES: TrackerSource[] = [];

type TrackerSourcesStatus =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "absent" }
  | { kind: "error"; message: string }
  | { kind: "ready"; sources: TrackerSource[] };

/**
 * One read of `tracker.source.list`, once the principal is known ( the op is org-level at
 * viewer role, so a known principal of the org may call it; with no whoami nothing is
 * requested). `refresh` re-reads after the caller's own action and re-reads
 * `namespace.list_mine` into the store so the picker and the role chips see the new
 * grant.
 */
export function useTrackerSources(org: string): {
  status: TrackerSourcesStatus;
  sources: TrackerSource[];
  selfService: boolean;
  refresh: (opts?: { fresh?: boolean }) => Promise<void>;
} {
  const whoami = useStore((s) => s.whoami);
  const setMyNamespaces = useStore((s) => s.setMyNamespaces);
  const [status, setStatus] = useState<TrackerSourcesStatus>({ kind: "idle" });
  const [selfService, setSelfService] = useState(false);
  const [nonce, setNonce] = useState(0);
  const freshNext = useRef(false);
  const may = !!whoami && !!org;

  useAbortableEffect(
    async (signal, live) => {
      if (!may) return;
      setStatus((s) => (s.kind === "ready" ? s : { kind: "loading" }));
      try {
        const fresh = freshNext.current;
        freshNext.current = false;
        const r = await listTrackerSources(org, { signal, fresh });
        if (!live()) return;
        setStatus({ kind: "ready", sources: sortSources(r.sources ?? []) });
        setSelfService(r.self_service);
      } catch (e) {
        if (!live()) return;
        if (isOpAbsent(e)) setStatus({ kind: "absent" });
        else setStatus({ kind: "error", message: humanizeError(e, { read: true }) });
      }
    },
    [org, may, nonce],
  );

  const refresh = useCallback(
    async (opts: { fresh?: boolean } = {}) => {
      if (opts.fresh) freshNext.current = true;
      setNonce((n) => n + 1);
      resetNamespaceRoleCache();
      try {
        setMyNamespaces(await listMine(org));
      } catch {
        /* the picker refetches on open */
      }
    },
    [org, setMyNamespaces],
  );

  return {
    status,
    sources: status.kind === "ready" ? status.sources : NO_SOURCES,
    selfService: status.kind === "ready" && selfService,
    refresh,
  };
}

interface RecordActions {
  busy: string | null;
  open: (ns: TrackerSourceNamespace) => void;
  /** `confirm` — a chip confirms first; the header's Join button is the one direct verb. */
  join: (ns: TrackerSourceNamespace, confirm: boolean) => Promise<void>;
  request: (ns: TrackerSourceNamespace) => Promise<void>;
  cancel: (ns: TrackerSourceNamespace) => Promise<void>;
  leave: (ns: TrackerSourceNamespace) => Promise<void>;
}

/** Join, request, withdraw, leave and Open on a record namespace — the
 *  shared helpers in `lib/joinActions.ts`, then `refresh`. */
export function useRecordActions(org: string, refresh: () => Promise<void>): RecordActions {
  const identity = useStore((s) => s.identity);
  const setIdentity = useStore((s) => s.setIdentity);
  const navigate = useStore((s) => s.navigate);
  const [busy, setBusy] = useState<string | null>(null);
  // Back from a tracker's Patterns board: the entry Open left names the namespace it was
  // in (the switch made on it rewrote its address), and arriving on it switches back, once,
  // saving what Open decided (`open`); with nothing to save it forgets the pick Open made.
  useEffect(() => {
    const state = history.state as Record<string, unknown> | null;
    const left = state?.loomNamespaceLeft;
    if (typeof left !== "string") return;
    patchEntry({ loomNamespaceLeft: undefined, loomSavedLeft: undefined });
    const now = useStore.getState().identity;
    if (!now || now.namespace === left) return;
    setIdentity({ ...now, namespace: left });
    if (typeof state?.loomSavedLeft === "string") savePick(state.loomSavedLeft);
    else {
      // A link opened the namespace Back returns to: it is the link's again, so the next
      // round from here saves it no more than this one did.
      forgetSavedNamespace();
      useStore.getState().setLinkOpened(left);
    }
    toast(`Switched back to ${left}`, "info");
  }, []);
  const target = (ns: TrackerSourceNamespace): JoinTarget => ({
    org,
    namespace: ns.namespace,
    label: namespaceLabel(ns),
  });

  const join = async (ns: TrackerSourceNamespace, confirm: boolean) => {
    if (
      confirm &&
      !(await confirmAction({
        title: `Join the ${RECORD_NOUN}?`,
        message:
          "Open tracker — joins instantly, read-only. Agents you mint a token for can then ask about its issues, PRs and checks.",
        confirmLabel: "Join",
      }))
    )
      return;
    setBusy(ns.namespace);
    try {
      if (await joinTarget(target(ns), "viewer")) await refresh();
    } finally {
      setBusy(null);
    }
  };
  const request = async (ns: TrackerSourceNamespace) => {
    if (
      !(await confirmAction({
        title: `Request access to the ${RECORD_NOUN}?`,
        message: `${PRIVATE_SOURCE_SENTENCE} Everything on a tracker is read-only.`,
        confirmLabel: "Request access",
      }))
    )
      return;
    setBusy(ns.namespace);
    try {
      if (await joinTarget(target(ns), "viewer")) await refresh();
    } finally {
      setBusy(null);
    }
  };
  const cancel = async (ns: TrackerSourceNamespace) => {
    setBusy(ns.namespace);
    try {
      if (await withdrawTarget(target(ns))) await refresh();
    } finally {
      setBusy(null);
    }
  };
  const leave = async (ns: TrackerSourceNamespace) => {
    setBusy(ns.namespace);
    try {
      if (await leaveTarget(target(ns), namespaceState(ns) === "held")) await refresh();
    } finally {
      setBusy(null);
    }
  };
  /** Open = the picker on that tracker namespace and the Graph view in Patterns mode, as
   *  a new history entry with a way back to Repositories (in the namespace it left). The
   *  namespace switch is said in a toast, so the side effect of the jump is never silent. */
  const open = (ns: TrackerSourceNamespace) => {
    if (!identity) return;
    // What Back saves: the pick Open replaces, else the namespace Open leaves, unless a link
    // opened that one for the tab (a link's namespace is never saved).
    const left = identity.namespace;
    const keep = getSavedNamespace() ?? (useStore.getState().linkOpened === left ? null : left);
    patchEntry({ loomNamespaceLeft: left, loomSavedLeft: keep });
    setIdentity({ ...identity, namespace: ns.namespace });
    setSavedNamespace(ns.namespace);
    navigate("graph", { query: { mode: "patterns" }, back: "Repositories" });
    toast(`Switched to ${ns.namespace}`, "info");
  };
  return { busy, open, join, request, cancel, leave };
}

/** What fills the tracker and how its last feed run ended. Nothing for a `feed` the
 *  server did not send: it is a release behind, or could not read the report. */
function FeedRows({ feed }: { feed: TrackerSource["feed"] }) {
  if (feed === undefined) return null;
  if (feed === null) {
    return (
      <MetaRow label={FILLED_BY_LABEL} tone="muted">
        {FEED_NOT_REPORTED}
      </MetaRow>
    );
  }
  return (
    <>
      <MetaRow label={FILLED_BY_LABEL}>{feedProviderLabel(feed.provider)}</MetaRow>
      {feed.ok ? (
        <MetaRow label={LAST_FILLED_LABEL}>
          <ListTime time={feed.last_run_at} />
        </MetaRow>
      ) : (
        // The report holds one time, and that run filled nothing: no "Last filled" row.
        <MetaRow label={LAST_FEED_ERROR_LABEL} tone="danger">
          {feedErrorText(feed.error)} · <ListTime time={feed.last_run_at} />
        </MetaRow>
      )}
    </>
  );
}

/** How many answer templates the tracker provides, opening to each one it does not and
 *  the inputs it needs. Nothing while unchecked, or from a server a release behind. */
function TemplatesRow({ readiness }: { readiness: TrackerSource["contract"]["readiness"] }) {
  if (!readiness) return null;
  const line = templatesLine(readiness.ready, readiness.not_provided.length);
  return (
    <MetaRow label="templates">
      {readiness.not_provided.length === 0 ? (
        line
      ) : (
        <details>
          <Summary>{line}</Summary>
          <ul className="mt-1 space-y-0.5" aria-label="Templates not provided">
            {readiness.not_provided.map((n) => (
              <li key={n.template} className="break-words">
                <span className="font-mono">{n.template}</span> needs{" "}
                <span className="font-mono">{n.missing.join(", ")}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </MetaRow>
  );
}

/**
 * A tracker's diagnostics in the card's Details disclosure: name, host, database, origin
 * and its state in plain words. Its verbs (Check now, and for its admin Edit mapping /
 * Rotate / Retire) live in one place — the Trackers list on the same page — and Details
 * links there.
 */
export function RecordSourceDetails({
  source: s,
  manageable = false,
}: {
  source: TrackerSource;
  /** The caller administers it: link to its row in the Trackers list. */
  manageable?: boolean;
}) {
  const status = trackerStatus(s);
  return (
    // biome-ignore lint/a11y/useSemanticElements: a labelled block of read-only facts, not form fields
    <div role="group" aria-label={`Tracker ${s.name}`}>
      <MetaList>
        <MetaRow label="tracker" mono>
          {s.name}
        </MetaRow>
        <MetaRow label="host" mono>
          <TextClamp text={s.port ? `${s.host}:${s.port}` : s.host} reach="tooltip" mono />
        </MetaRow>
        <MetaRow label="database" mono>
          {s.database || "—"}
        </MetaRow>
        <MetaRow label="origin">{operatorOwned(s) ? "set up by the operator" : "added from the dashboard"}</MetaRow>
        <MetaRow
          label="state"
          tone={
            status.tone === "danger"
              ? "danger"
              : status.tone === "warn"
                ? "warn"
                : status.tone === "muted"
                  ? "muted"
                  : "default"
          }
        >
          {status.label} — {status.detail}
        </MetaRow>
        <TemplatesRow readiness={s.contract.readiness} />
        <FeedRows feed={s.feed} />
      </MetaList>
      {manageable && (
        <a
          href={`#${trackerAnchor(s.name)}`}
          className="mt-1 inline-flex min-h-8 items-center text-xs pointer-coarse:min-h-11"
        >
          Check, rotate or retire in Trackers
          <Icon name="arrow-down" size="xs" aria-hidden="true" className="ml-1" />
        </a>
      )}
    </div>
  );
}
