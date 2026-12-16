import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { CuratorRequest } from "../../api/curator";
import { requestCost, requestMade } from "../../lib/curatorWords";
import { errorLine } from "../../lib/errorWords";
import { timeOfDay } from "../../lib/format";
import { parseChTime } from "../../lib/chTime";
import { useVisiblePoll } from "../../lib/hooks";

/** How often an open request is read again. */
export const POLL_MS = 15_000;
/** How long a request waits for the curator's worker before the server reads it as
 *  expired: the server's queued age, which the report does not serve. */
export const QUEUED_AGE_MS = 20 * 60_000;
/** How long after it was filed a request that ended stays on the tab. */
export const ENDED_SHOWN_MS = 60 * 60_000;

const ASK_AGAIN = "Ask again; if it happens again, an administrator of the deployment checks the curator worker.";

/** "1 proposal", "37 proposals". */
export const counted = (n: number) => `${n.toLocaleString()} ${n === 1 ? "proposal" : "proposals"}`;

/** What the tab says of a request in each state; null for a state it has no words for. A
 *  request that made model calls says what they cost once it is done, and once the
 *  namespace left assist mode under it. */
function lineOf(request: CuratorRequest): string | null {
  switch (request.state) {
    case "queued": {
      const at = timeOfDay(request.filed_at);
      return `Opinions requested${at ? ` at ${at}` : ""}. The curator starts at its next check, within 5 minutes.`;
    }
    case "running":
      return `The model is reading ${counted(request.asked)}.`;
    case "done": {
      const said = `${request.answered.toLocaleString()} of ${counted(request.asked)} got an opinion${requestCost(request)}.`;
      // Why the model work stopped early, in the server's words.
      return request.answered < request.asked && request.model_title ? `${said} ${request.model_title}.` : said;
    }
    case "expired":
      return `The request was not started within ${QUEUED_AGE_MS / 60_000} minutes and was dropped. ${ASK_AGAIN}`;
    case "abandoned":
      return `The request stopped before it finished. ${ASK_AGAIN}`;
    case "mode_changed":
      return `The namespace left assist mode before the request finished. Opinions are asked for in assist mode.${requestMade(request)}`;
    default:
      return null;
  }
}

/**
 * The state of the namespace's newest request for opinions, on one line, with what its
 * model calls cost once it ended. `request` comes
 * with the panel's opinions read, and `onPoll` asks the panel to make that read again:
 * every 15 seconds while the request is queued or running and the page is visible. A
 * request still queued once the server's queued age has passed since it was filed is read
 * one last time. A request that ended is shown for an hour after it was filed. `failure`
 * is what a read of the opinions failed with, null when none did: the line stays and says
 * why, with Retry, which calls `onRetry`. With no request to show, the failure and Retry
 * are the line. Its words are true of every read the tab makes, the one that brings the
 * request and each later page's.
 */
export function ProposalOpinionsState({
  request,
  failure,
  onPoll,
  onRetry,
}: {
  request: CuratorRequest | null;
  failure: unknown;
  onPoll: () => void;
  onRetry: () => void;
}) {
  const state = request?.state;
  const filed = parseChTime(request?.filed_at)?.getTime() ?? null;
  // The request whose queued age has passed: the read that found it so was its last.
  const [aged, setAged] = useState<string | null>(null);
  const open = state === "running" || (state === "queued" && aged !== request?.request_id);
  useVisiblePoll(
    () => {
      if (request && state === "queued" && filed !== null && Date.now() - filed >= QUEUED_AGE_MS)
        setAged(request.request_id);
      onPoll();
    },
    POLL_MS,
    open,
  );
  const ended = state !== "queued" && state !== "running";
  const old = ended && filed !== null && Date.now() - filed > ENDED_SHOWN_MS;
  const line = request && !old ? lineOf(request) : null;
  const failed = failure != null;
  const why = failed ? `Couldn't load the model's opinions: ${errorLine(failure, { read: true })}` : null;
  return (
    <div className={line || failed ? "mb-2 flex flex-wrap items-center gap-2 text-sm text-text-muted" : undefined}>
      {/* Mounted empty, so a change of state is announced once. */}
      <span role="status" data-testid="opinions-request-state">
        {line}
        {line && failed && " "}
        {why}
      </span>
      {failed && (
        <Button type="secondary" htmlType="button" onClick={onRetry}>
          Retry
        </Button>
      )}
    </div>
  );
}
