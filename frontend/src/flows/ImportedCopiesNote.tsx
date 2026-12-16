import { useEffect, useState } from "react";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { sharedCollections } from "../lib/collectionPlaces";
import { andList, fmtInt } from "../lib/format";
import type { KnowledgeSource, PlaceNoun } from "../lib/knowledgeSources";
import { isCollectionName } from "../lib/namespace";
import { Loading } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";

/** What a place holds that a change of who reaches it opens. */
interface Held {
  sources: KnowledgeSource[];
  /** Collections sit inside it, or may: the list of collections was not read whole. */
  inside: boolean;
}

/** A place's sources and the collections inside it, as a dialog that changes who reaches
 *  the place reads them. */
export interface ImportedCopies {
  /** Null while it is read; "failed" when a read failed or was refused. */
  read: Held | "failed" | null;
  /** Retry's read is running, with the failure still on screen. */
  retrying: boolean;
  retry: () => void;
}

/** Reads the place each time `enabled` turns true (its dialog opens for someone who can
 *  change it) and on Retry. A collection's children come from the shared collections read,
 *  called directly: a failure there is a failed read here, never "none inside". */
export function useImportedCopies(org: string, namespace: string, enabled: boolean): ImportedCopies {
  const [seq, setSeq] = useState(0);
  const [state, setState] = useState<{ key: string; seq: number; read: Held | "failed" } | null>(null);
  const key = `${org}/${namespace}`;
  useEffect(() => {
    if (!enabled) {
      // Dropped, so the next open reads again and never shows the last open's answer.
      setState(null);
      return;
    }
    let live = true;
    const ctl = new AbortController();
    Promise.all([
      listKnowledgeSources({ org, namespace }, { signal: ctl.signal }),
      isCollectionName(namespace) ? sharedCollections(org) : null,
    ])
      .then(([list, page]) => {
        if (!live) return;
        const inside = !!page && (page.collections.some((c) => c.parent === namespace) || !!page.next_cursor);
        setState({ key, seq, read: { sources: list.sources, inside } });
      })
      .catch(() => {
        if (live) setState({ key, seq, read: "failed" });
      });
    return () => {
      live = false;
      ctl.abort();
    };
  }, [enabled, org, namespace, key, seq]);
  // An answer for a place the dialog has left never shows under the new one.
  const read = state?.key === key ? state.read : null;
  return { read, retrying: read === "failed" && state?.seq !== seq, retry: () => setSeq((n) => n + 1) };
}

function isConnected(s: KnowledgeSource): boolean {
  return s.credential_mode === "connected";
}

/** Whether removing a person may stop a source: a connected source is listed, or the
 *  sources are not known. */
export function connectedSourceMayStop(copies: ImportedCopies): boolean {
  return copies.read === null || copies.read === "failed" || copies.read.sources.some(isConnected);
}

/** How many collection-wide sources are named before the rest are counted. */
const NAMED = 3;

/** "1 source checks" or "3 sources check". */
function counted(n: number, one: string, many: string): string {
  return n === 1 ? `1 source ${one}` : `${fmtInt(n)} sources ${many}`;
}

/** One sentence per rule the sources state, the rule that opens the most first. A source
 *  with no rule, `not_stated` or a code this dashboard does not know is worded as one the
 *  change may open, never as closed. */
function sentences(held: Held, who: string, removal: boolean): string[] {
  const stating = (policy: string) => held.sources.filter((s) => s.access_rule?.reader_policy === policy);
  const wide = stating("collection_wide").map((s) => s.name);
  const checked = stating("source_permission_checked").length;
  const team = stating("current_team_access").length;
  const owner = stating("owner_only").length;
  const nobody = stating("unavailable").length;
  const unstated = held.sources.length - wide.length - checked - team - owner - nobody;
  const out: string[] = [];
  if (wide.length > 0) {
    const more = wide.length - NAMED;
    const listed = more > 0 ? `${wide.slice(0, NAMED).join(", ")} and ${fmtInt(more)} more` : andList(wide);
    out.push(`${who} can read every copy imported by ${listed}, whatever the provider permits.`);
  }
  if (checked > 0)
    out.push(
      `${counted(checked, "checks", "check")} the provider's permissions: ${who} reads a copy only where the provider also admits them.`,
    );
  if (team > 0)
    out.push(
      `${counted(team, "is read by its owner and by each member who links their own account", "are read by their owner and by each member who links their own account")}: ${who} can link theirs.`,
    );
  if (owner > 0)
    out.push(
      `${counted(owner, "shows its copies to its owner", "show their copies to their owner")} alone: nothing changes there.`,
    );
  if (nobody > 0)
    out.push(`${counted(nobody, "shows its copies", "show their copies")} to nobody on this deployment for now.`);
  if (unstated > 0)
    out.push(
      `${counted(unstated, "does not say who can read its copies", "do not say who can read their copies")}: this change may open them.`,
    );
  if (held.inside) out.push(`${who} also reaches the collections inside this one, and what their sources imported.`);
  if (removal && held.sources.some(isConnected))
    out.push(
      "Removing a person, or lowering them below writer, stops a connected source they own here and deletes its copies.",
    );
  return out;
}

/** What a change of who reaches a place does to the documents its sources imported there.
 *  Nothing for a place with no source and no collection inside. */
export function ImportedCopiesNote({
  copies,
  who,
  noun,
  removal = false,
}: {
  copies: ImportedCopies;
  /** Whoever the change lets in, as a sentence starts: "Anyone you add". */
  who: string;
  /** What the copy calls the place. */
  noun: PlaceNoun;
  /** The dialog also removes and lowers people: say what that does to a connected source. */
  removal?: boolean;
}) {
  const { read } = copies;
  const lines = read === null || read === "failed" ? [] : sentences(read, who, removal);
  if (read !== null && read !== "failed" && lines.length === 0) return null;
  return (
    <>
      {/* The margin only once the line shows: an answer inside 300 ms moves nothing. */}
      {read === null && (
        <Loading layout="inline" label={`Loading the ${noun}'s document sources`} className="not-empty:mt-3" />
      )}
      {/* Mounted and displayed while it reads, so the sentences that arrive are announced. */}
      <div role="status" className="space-y-1 text-sm text-text-muted not-empty:mt-3">
        {lines.map((line) => (
          <p key={line}>{line}</p>
        ))}
        {read === "failed" && (
          <div className="flex items-center gap-2">
            <p>The sources here could not be read: this change may open imported documents.</p>
            <BusyButton type="secondary" htmlType="button" busy={copies.retrying} onClick={copies.retry}>
              Retry
            </BusyButton>
          </div>
        )}
      </div>
    </>
  );
}
