// What a source worker profile's authorization server sent the browser back with, kept for
// one page load. The code is a credential until the finish spends it: it leaves the address
// before the page's first request and is held in this module alone, never in localStorage,
// sessionStorage, a cookie or the history state, so no later request, referrer or reload
// carries it.

/** The dashboard address a profile's redirect address names. */
export const WORKER_CONNECT_PATH = "/worker-connect/callback";

export interface WorkerConnectReturn {
  state: string | null;
  code: string | null;
  error: string | null;
}

let returned: WorkerConnectReturn | null = null;

/** On the callback address, take `state`, `code` and `error` from the query and leave the
 *  bare path in the address. A second call finds the bare path and keeps what the first
 *  took. */
export function takeWorkerConnectReturn(): void {
  const { pathname, search, hash } = window.location;
  if (pathname.replace(/\/$/, "") !== WORKER_CONNECT_PATH || (!search && !hash)) return;
  const query = new URLSearchParams(search);
  returned = { state: query.get("state"), code: query.get("code"), error: query.get("error") };
  history.replaceState(history.state, "", WORKER_CONNECT_PATH);
}

/** The values taken, handed out once: a second caller gets null. */
export function consumeWorkerConnectReturn(): WorkerConnectReturn | null {
  const out = returned;
  returned = null;
  return out;
}
