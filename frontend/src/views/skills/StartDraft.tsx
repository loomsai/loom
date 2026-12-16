// "Start a skill draft": the control that opens the editor of a new skill on a text the
// server built from memories. It reads, and the only write is the editor's save. The seed
// is a prop of the editor's dialog: nothing of a memory is put in an address or kept.
import { lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import {
  getMemory,
  getMemoryById,
  listMemories,
  rowIdentity,
  type Identity,
  type MemoryDetail,
  type MemoryListResponse,
} from "../../api";
import type { CuratorFindings } from "../../api/curator";
import { Alert, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { useAbortableEffect } from "../../lib/hooks";
import { isMemoryNamespace } from "../../lib/namespace";
import { useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { chosen, draftSeed, unread, type Candidate, type SkillSeed, type Stopped } from "./fromMemories";

// The editor is read when a start opens it: the pages the control is on do not carry it.
const SkillEditor = lazy(() => import("./SkillEditor").then((m) => ({ default: m.SkillEditor })));

/** The pinned memories one start lists: the rest count as past what a draft may cite. */
const PINNED_PAGE = 200;

const NO_SKILLS = "This namespace holds no skills: a skill lives in a memory namespace.";

/** The memories a start names, and how many more the read did not return. */
interface Gathered {
  candidates: Candidate[];
  unlisted?: number;
}

/** The control, and what it says and opens: a card draws the first as its action and the
 *  second under its heading. */
export interface DraftStart {
  control: ReactNode;
  notice: ReactNode;
}

type Scope = Pick<Identity, "org" | "namespace">;

const sameWriter = (a: Identity, b: Identity) =>
  a.agent === b.agent && a.user_id === b.user_id && a.session_id === b.session_id;

/**
 * A start of a draft of `id.namespace`. The control stays in view when it cannot be used,
 * with the reason: the role a save needs, a namespace that holds no skills, then `blocked`,
 * the start's own. A press runs `gather`, then one request for the text; either can stop
 * the start, which then says why and opens no editor. A change of namespace, or the control
 * leaving the page, drops a start under way.
 */
function useDraftStart(
  id: Scope,
  blocked: string | null,
  gather: (signal: AbortSignal) => Promise<Gathered | Stopped>,
) {
  const saveReason = useOpReason("skill.save", id.namespace);
  const mine = useStore((s) => s.myNamespaces);
  const reason = saveReason ?? (isMemoryNamespace(id.namespace, mine) ? blocked : NO_SKILLS);
  // A new object at each press: the start it asks for runs once.
  const [asked, setAsked] = useState<Scope | null>(null);
  const [stopped, setStopped] = useState<Stopped | null>(null);
  const [seed, setSeed] = useState<SkillSeed | null>(null);

  // What is held is another namespace's.
  useEffect(() => {
    setAsked(null);
    setStopped(null);
    setSeed(null);
  }, [id.org, id.namespace]);

  useAbortableEffect(
    async (signal, live) => {
      if (!asked) return;
      // Neither rejects: a read that fails is answered as why the start stopped.
      const got = await gather(signal);
      const result = "stopped" in got ? got : await draftSeed(asked, got.candidates, got.unlisted ?? 0, signal);
      if (!live()) return;
      setAsked(null);
      if ("stopped" in result) setStopped(result);
      else setSeed(result.seed);
    },
    [asked],
  );

  const reading = asked !== null;
  const control = (
    <Unavailable reason={reason}>
      <BusyButton
        type="secondary"
        htmlType="button"
        // A start that has its text holds the control until its editor closes: the editor's
        // module may still be loading, and a second start would land under the first.
        busy={reading || seed !== null}
        onClick={() => {
          setStopped(null);
          setAsked({ org: id.org, namespace: id.namespace });
        }}
      >
        {reading ? "Reading the memories" : "Start a skill draft"}
      </BusyButton>
    </Unavailable>
  );
  const notice = (
    <>
      {stopped && (
        <div className="mb-2">
          <Alert
            role={stopped.failed ? "alert" : "status"}
            state={stopped.failed ? "danger" : "info"}
            text={stopped.stopped}
          />
        </div>
      )}
      {seed && (
        <Suspense fallback={null}>
          <SkillEditor namespace={id.namespace} name={null} seed={seed} onClose={() => setSeed(null)} />
        </Suspense>
      )}
    </>
  );
  return { control, notice };
}

/** The start in the drawer of a procedural memory: the row the drawer read, with no
 *  further read of it. */
export function MemoryDraftStart({
  identity,
  memoryKey,
  detail,
}: {
  identity: Scope;
  memoryKey: string;
  detail: MemoryDetail;
}) {
  const candidate = { key: memoryKey, userId: detail.user_id, sensitivity: detail.sensitivity, id: detail.memory_id };
  const { leftOut } = chosen([candidate]);
  const blocked = leftOut.user
    ? "A memory filed under a user is not copied into a skill: erasing that user would not reach the copy."
    : leftOut.high
      ? "A memory labelled high is not copied into a skill."
      : detail.memory_id
        ? null
        : "The memory's id was not answered, so it cannot be named as evidence.";
  const start = useDraftStart(identity, blocked, async () => ({ candidates: [candidate] }));
  return (
    <div className="mt-1">
      {start.control}
      {start.notice}
    </div>
  );
}

/** The start on the Startup budget card: the namespace's pinned memories, last written
 *  first, whichever agent, user or session holds them, as the card counts them. A list row
 *  holds no id, and the server reads a key's newest row, whoever wrote it: each row the
 *  start keeps is read under its writer, one after another, for the id of the row the
 *  draft is to copy. A read that fails, or that does not answer that writer's row, stops
 *  the start, and no row labelled high is read. `pinned` is how many the card counts, null
 *  when it could not count them. */
export function usePinnedDraftStart(identity: Identity, pinned: number | null): DraftStart {
  return useDraftStart(identity, pinned === 0 ? "No pinned fact to start from." : null, async (signal) => {
    let page: MemoryListResponse;
    try {
      // Both axes are open: a pin filed under a user is listed, and counted as left out.
      page = await listMemories({ ...identity, user_id: "*", session_id: "*" }, PINNED_PAGE, {
        pinnedOnly: true,
        include_profile: true,
        // No value: the server writes the text from the memories it reads.
        fields: ["memory_key", "version", "agent", "user_id", "session_id", "sensitivity"],
        signal,
      });
    } catch (e) {
      return unread("The pinned facts", e);
    }
    // The server copies a key's last written row: of two pins of a key, that one is kept.
    const entries = [...page.entries].sort((a, b) => b.version - a.version);
    const listed: (Candidate & { writer: Identity })[] = entries.map((e) => ({
      key: e.memory_key,
      userId: e.user_id,
      sensitivity: e.sensitivity,
      writer: rowIdentity(identity, e),
    }));
    const unlisted = Math.max(0, page.total - page.entries.length);
    for (const candidate of chosen(listed, unlisted).kept) {
      try {
        const row = await getMemory(candidate.writer, candidate.key, { signal });
        // Where the writer holds no row of the key, the read answers another agent's.
        if (!row.found || !row.memory_id || !sameWriter(rowIdentity(identity, row), candidate.writer))
          return unread(candidate.key);
        candidate.id = row.memory_id;
      } catch (e) {
        return unread(candidate.key, e);
      }
    }
    return { candidates: listed, unlisted };
  });
}

/** The start on a card of findings: the facts it lists, once each, in the order listed.
 *  A finding names its fact by id and key only, so each is read for who holds it and how it
 *  is labelled, one after another; a read that answers no row of this namespace stops the
 *  start. No value of a row labelled high is read. */
export function useFindingsDraftStart(identity: Scope, section: CuratorFindings | null | undefined): DraftStart {
  const listed = !section || section.unavailable ? [] : section.items;
  return useDraftStart(identity, listed.length === 0 ? "No listed fact to start from." : null, async (signal) => {
    // A fact can be listed under more than one reason.
    const facts = [...new Map(listed.map((f) => [f.memory_id, f])).values()];
    const candidates: Candidate[] = [];
    for (const fact of facts) {
      try {
        const row = await getMemoryById(identity.org, fact.memory_id, { omit_high_value: true, signal });
        if (!row.found || row.namespace !== identity.namespace) return unread(fact.memory_key);
        candidates.push({ key: row.memory_key, userId: row.user_id, sensitivity: row.sensitivity, id: row.memory_id });
      } catch (e) {
        return unread(fact.memory_key, e);
      }
    }
    return { candidates };
  });
}
