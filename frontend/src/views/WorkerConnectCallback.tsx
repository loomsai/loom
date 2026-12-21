/**
 * Where a source worker profile's authorization server sends the browser back
 * (`/worker-connect/callback`). The state and the code left the address before the page's
 * first request (lib/workerConnect.ts); this page posts them once to the finish route with
 * the person's token, then opens the Documents page of the collection the attempt started in,
 * whose Sources section says how it ended. An attempt that names no collection ends here.
 */
import { useEffect, useRef, useState, type MouseEvent } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { finishWorkerConnect, type WorkerConnectOutcome } from "../api/connections";
import { Loading, PageHeader } from "../components/ui";
import { PageContainer } from "../layout/PageContainer";
import { isModifiedClick } from "../lib/graphLink";
import { useMounted } from "../lib/hooks";
import { replacePage } from "../lib/navigation";
import { loadHref, useStore } from "../lib/state";
import { consumeWorkerConnectReturn, type WorkerConnectReturn } from "../lib/workerConnect";

// The finish route's own bounds: a longer value is refused there, so it is not sent.
const MAX_STATE_CHARS = 256;
const MAX_CODE_CHARS = 2048;
const MAX_ERROR_CHARS = 256;

/** The words that reach Documents: each of them names the collection to return to. */
const RETURNS = new Set(["connected", "declined", "unavailable"]);

const ENDED = {
  nothing: "Nothing to finish",
  expired: "That attempt expired: connect again.",
  failed: "The account could not be connected.",
} as const;

/** The finish's body for what the address held, or null with nothing to finish. An error
 *  wins over a code: a declined consent redeems nothing. */
function finishBody(returned: WorkerConnectReturn | null): WorkerConnectOutcome | null {
  const state = returned?.state;
  if (!state || state.length > MAX_STATE_CHARS) return null;
  if (returned.error) return { state, error: returned.error.slice(0, MAX_ERROR_CHARS) };
  if (!returned.code || returned.code.length > MAX_CODE_CHARS) return null;
  return { state, code: returned.code };
}

export function WorkerConnectCallback() {
  const mounted = useMounted();
  const navigate = useStore((s) => s.navigate);
  const [shown, setShown] = useState<"finishing" | keyof typeof ENDED>("finishing");
  // One finish for a page load: a second run of the effect, or a second mount, posts nothing.
  const started = useRef(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const body = finishBody(consumeWorkerConnectReturn());
    if (!body) {
      setShown("nothing");
      return;
    }
    // Not cancelled when the page is left: the attempt is spent once the server reads it.
    finishWorkerConnect(body).then(
      (out) => {
        if (out.namespace && RETURNS.has(out.status)) {
          // A page load: every build serves /library, and the page moves it to /documents.
          replacePage(loadHref("knowledge", { sources: "open", worker_account: out.status }, out.namespace));
        } else if (mounted.current) setShown(out.status === "expired" ? "expired" : "failed");
      },
      () => {
        if (mounted.current) setShown("failed");
      },
    );
  }, [mounted]);

  return (
    <PageContainer>
      <PageHeader title="Connect an account" />
      {shown === "finishing" ? (
        <Loading label="Finishing the connection…" layout="inline" />
      ) : (
        <>
          <p role="status" className="mb-2 text-sm">
            {ENDED[shown]}
          </p>
          <Link
            href={loadHref("knowledge", {})}
            size="sm"
            onClick={(e: MouseEvent) => {
              if (isModifiedClick(e)) return;
              e.preventDefault();
              navigate("knowledge", { query: {} });
            }}
          >
            Open Documents
          </Link>
        </>
      )}
    </PageContainer>
  );
}
