import type { ProposalCitationCheck } from "../api/review";
import { fmtInt } from "./format";

/** Why a citation's quote was not found in the revision it cites, in words, by the reason
 *  code the quote check gives. The Library's quote check keeps its own sentences, which
 *  speak about the open document. */
export const CITATION_REASON_WORDS: Record<string, string> = {
  superseded: "the document changed since",
  missing: "the document is no longer available",
  unreadable: "you cannot read the document",
  over_budget: "not checked: too many citations",
  too_large: "the document is too large to check",
  revision_not_recorded: "no revision was recorded",
  quote_too_short: "the quote is too short to check",
  partial_word: "the quote cuts a word",
  kind_not_checked: "only documents are checked",
};

/** The words for a reason code; a code this build does not know, as the server sent it. */
export const citationReason = (code: string): string =>
  Object.hasOwn(CITATION_REASON_WORDS, code) ? CITATION_REASON_WORDS[code] : code;

/** What `found` says, shown wherever a count of found citations is. */
export const FOUND_NOTE = "Found means the words are in the cited text, not that they support the claim.";

/** The name of the list of accepted keys with a citation not found, in a batch's result. */
export const CITATIONS_NOT_FOUND = "Citations not found";

/** What an acceptance says of the accepted fact's citations when the server's check after
 *  the decision did not find some: how many, of all the fact cites. "" for no check, for
 *  one that did not run and for one with nothing missing. It names no cited document. */
export function citationsMissed(check: ProposalCitationCheck | null | undefined): string {
  if (!check?.checked) return "";
  const counts = check.verdict_counts ?? {};
  const missed = counts.not_in_cited_revision ?? 0;
  if (missed <= 0) return "";
  const cited = (counts.found ?? 0) + missed + (counts.unchecked ?? 0);
  if (cited === 1) return "Its citation was not found.";
  return `${fmtInt(missed)} of its ${fmtInt(cited)} citations ${missed === 1 ? "was" : "were"} not found.`;
}
