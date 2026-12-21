// The Source row of a proposal's review: where its writer said the text came from and
// whether the reader can still read that source. The source is the writer's statement:
// the server stores it and does not verify it.
import type { MemoryProposal, ProposalSource } from "../../api";
import { MetaRow } from "../../components/ui/Meta";

/** Each kind of source in words; a kind this build has no words for reads as another source. */
const KINDS: Record<string, string> = {
  conversation: "A conversation",
  learning: "A reviewed learning",
  run: "A run",
  contrast: "Two sessions compared",
  document: "An imported document",
  memory: "A memory of another namespace",
  extracted: "Extracted from messages",
  observed: "Captured from tool activity",
  consolidated: "Consolidated from other memories",
  app: "An application's own source",
};

/** What each state says of the source; `readable` says nothing beside its references. */
const STATES: Record<string, string> = {
  unavailable: "Cannot be read: it no longer exists, or you may not read it.",
  none: "Nothing is kept to read.",
  "": "Could not be checked.",
};

function Stated({ source }: { source: ProposalSource }) {
  if (source.state === "not_recorded") return <>Not recorded. The writer named no source.</>;
  const refs = source.state === "readable" ? source.refs : [];
  const state = STATES[source.state];
  return (
    <>
      {KINDS[source.kind] ?? "Another source"}
      {refs.length > 0 && (
        <>
          {": "}
          <span className="break-all font-mono">{refs.join(", ")}</span>
        </>
      )}
      {state && `. ${state}`}
    </>
  );
}

/** The **Source** row of a review. A server that sends no `source` draws no row. */
export function ProposalSourceRow({ proposal }: { proposal: MemoryProposal }) {
  const source = proposal.source;
  if (!source) return null;
  return (
    <MetaRow label="Source">
      <Stated source={source} />
      <span className="block text-text-muted">
        As its writer stated it{source.source_class ? ` (${source.source_class})` : ""}
      </span>
    </MetaRow>
  );
}
