// A proposal's citations as the server checked them for the reader: the count per verdict
// on the row of the Proposals list, and in the review the proposal's own counts with the
// cited documents the reader can read. Every count is the server's; none changes the
// advice, the order of the list or what a decision takes.
import { listProposals, type MemoryProposal, type ProposalCitationCheck, type Scope } from "../../api";
import { MetaRow } from "../../components/ui/Meta";
import { citationReason, FOUND_NOTE } from "../../lib/citationReasons";
import { useIdentity } from "../../lib/state";

/** The verdicts in the order they are written, each with its words. */
const VERDICTS = [
  ["found", "found"],
  ["not_in_cited_revision", "not in the cited revision"],
  ["unchecked", "unchecked"],
] as const;
const VERDICT_WORDS: Record<string, string> = Object.fromEntries(VERDICTS);

/** The verdict a reason explains: a cut word is why a quote is not in its revision, and
 *  every other reason is why a citation was not checked. */
const reasonVerdict = (code: string) => (code === "partial_word" ? "not_in_cited_revision" : "unchecked");

const FAILED = "could not be read. Close and open the review again.";

/** The citations of `check` by verdict, a verdict at 0 left out, each with why in brackets:
 *  one reason that covers the whole count alone, else each reason with its count. A check
 *  that did not run, or counted nothing, says so and shows no number. */
export function citationLine(check: ProposalCitationCheck): string {
  if (!check.checked) return "not checked on this page";
  const reasons = Object.entries(check.reason_counts ?? {}).filter(([, n]) => n > 0);
  const parts = VERDICTS.flatMap(([verdict, words]) => {
    const count = check.verdict_counts?.[verdict] ?? 0;
    if (count <= 0) return [];
    const own = reasons.filter(([code]) => reasonVerdict(code) === verdict);
    const why =
      own.length === 1 && own[0][1] === count
        ? citationReason(own[0][0])
        : own.map(([code, n]) => `${n} ${citationReason(code)}`).join(", ");
    return [`${count} ${words}${why ? ` (${why})` : ""}`];
  });
  return parts.join(", ") || "not checked";
}

/** Whether `check` holds a count to show. */
const counted = (check: ProposalCitationCheck): boolean =>
  check.checked && VERDICTS.some(([verdict]) => (check.verdict_counts?.[verdict] ?? 0) > 0);

/** The line under a list row's advice. A proposal without a check draws nothing. */
export function ProposalCitations({ check }: { check: ProposalCitationCheck | null | undefined }) {
  if (!check) return null;
  return (
    <div className="mt-1 text-xs" data-testid="proposal-citations">
      <span className="tabular">Citations: {citationLine(check)}</span>
      {counted(check) && <span className="block text-text-muted">{FOUND_NOTE}</span>}
    </div>
  );
}

/** What a review holds of its proposal's own check: the answer of the read by key, null
 *  when that answer carries none, or `failed`. */
export type CitationRead = ProposalCitationCheck | "failed" | null;

/** The check of `proposal` alone, read by its key: a list row's counts come from a check
 *  shared by its page, which a proposal late on the page is not part of. */
export async function readCitations(scope: Scope, proposal: MemoryProposal): Promise<CitationRead> {
  try {
    const answer = await listProposals(scope, { keys: [proposal.memory_key] });
    const own = answer.proposals.find((p) => p.memory_id === proposal.memory_id);
    return own ? (own.citation_check ?? null) : "failed";
  } catch {
    return "failed";
  }
}

/** The Citations row of a review, for a proposal whose list row carries a check (`listed`):
 *  the proposal's own counts once `read` holds them, then each cited document the reader
 *  can read. A document's verdict is that of its quotes checked on this read, so its line
 *  also counts the quotes not found when the proposal was written, and a document of
 *  another namespace than the one shown is listed with its own. While the read is out,
 *  when it failed and when it ran no check, the row says so and shows no count. */
export function ReviewCitations({
  listed,
  read,
}: {
  listed: ProposalCitationCheck | null | undefined;
  read: CitationRead | undefined;
}) {
  const { namespace } = useIdentity();
  if (!listed || read === null) return null;
  const check = read === undefined || read === "failed" || !read.checked ? null : read;
  return (
    <MetaRow label="Citations">
      <span role="status">
        {check
          ? citationLine(check)
          : read === undefined
            ? "reading…"
            : read !== "failed" && read.reason === "over_budget"
              ? "not checked. Too many citations to check at once."
              : FAILED}
      </span>
      {check && counted(check) && <span className="block text-text-muted">{FOUND_NOTE}</span>}
      {check && (check.documents ?? []).length > 0 && (
        <ul className="m-0 mt-1 list-none space-y-0.5 p-0">
          {(check.documents ?? []).map((d, i) => (
            <li key={`${i}:${d.key}`} className="flex flex-wrap items-baseline gap-x-2">
              <span className="min-w-0 break-all font-mono">{d.key}</span>
              {d.namespace && d.namespace !== namespace && (
                <span className="min-w-0 break-all text-text-muted">{`in namespace ${d.namespace}`}</span>
              )}
              <span className="text-text-muted">{`revision ${d.revision}`}</span>
              <span>
                {Object.hasOwn(VERDICT_WORDS, d.verdict) ? VERDICT_WORDS[d.verdict] : d.verdict}
                {d.reason ? ` (${citationReason(d.reason)})` : ""}
                {(d.missed ?? 0) > 0 ? `, ${d.missed} ${VERDICT_WORDS.not_in_cited_revision}` : ""}
              </span>
            </li>
          ))}
        </ul>
      )}
      {check && (check.reason_counts?.unreadable ?? 0) > 0 && (
        <span className="block text-text-muted">A document you cannot read is counted and not named.</span>
      )}
    </MetaRow>
  );
}
