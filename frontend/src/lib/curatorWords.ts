// The words of the curator's report and of a request for the model's opinions: the Review
// queue's Curator tab and the request line of its Proposals tab.
import type { CuratorQuestionCount, CuratorRequest } from "../api/curator";
import { fmtDuration } from "./duration";
import { fmtInt } from "./format";

/** The name of the list of what a pass decided about its questions. */
export const QUESTIONS = "Questions";

/** One line of that list: the server's words for the code, the code itself when it sends
 *  none, and the count as sent. */
export const questionLine = (question: CuratorQuestionCount): string =>
  `${question.title || question.code}: ${fmtInt(question.count)}`;

/** How long a pass took. */
export const took = (durationMs: number): string => `Took ${fmtDuration(durationMs)}`;

/** Said on the Proposals card when one listing of the Proposals tab cannot hold the queue. */
export const OVER_SCAN_CAP = "More proposals are pending than the Proposals tab lists at once.";

/** How many pending proposals hold a stored opinion that is no longer served; "" for none. */
export function needNewOpinion(n: number | undefined): string {
  if (!n || n <= 0) return "";
  return n === 1 ? "1 needs a new opinion." : `${fmtInt(n)} need a new opinion.`;
}

/** What stands under a list of findings that draws `shown` of the `listed` rows the answer
 *  holds, asked with `limit`. The answer carries no total, so a list as long as the limit
 *  is never said to be whole; "" when every finding is drawn and listed. */
export function cutSentence(shown: number, listed: number, limit: number): string {
  const full = listed >= limit;
  if (shown < listed) return `Showing ${fmtInt(shown)} of ${full ? "at least " : ""}${fmtInt(listed)}.`;
  return full ? `Showing the first ${fmtInt(listed)}. Settle these to list the rest.` : "";
}

/** The control that draws the `n` listed rows a folded list holds back. */
export const showOther = (n: number): string => `Show the other ${fmtInt(n)}`;

const modelCalls = (calls: number): string => `${fmtInt(calls)} model ${calls === 1 ? "call" : "calls"}`;
// Four decimals, as the estimate shown before a request is sent.
const usd = (amount: number): string => `$${amount.toFixed(4)}`;

/** What a finished request's calls cost, as the clause after "got an opinion": it starts
 *  with the comma and ends before the full stop. "" for a request that made no call. */
export function requestCost(request: CuratorRequest): string {
  if (!(request.calls > 0)) return "";
  return request.usd == null ? ", cost unknown" : `, ${usd(request.usd)} for ${modelCalls(request.calls)}`;
}

/** What the calls a request made before the namespace left assist mode cost, as the
 *  sentence after that line: it starts with a space. "" for a request that made no call. */
export function requestMade(request: CuratorRequest): string {
  if (!(request.calls > 0)) return "";
  return ` It made ${modelCalls(request.calls)}, ${request.usd == null ? "cost unknown" : usd(request.usd)}.`;
}
