// The words of what a request, a run and a revision were served: the Runs page's request
// panel, the links that open it, the served key's chip and the Served revisions panel.

/** The first 8 characters of a request id, with an ellipsis when it is longer. */
export function shortRequest(id: string): string {
  return id.length > 8 ? `${id.slice(0, 8)}…` : id;
}

export const REQUEST = "Request";
export const requestChip = (id: string) => `${REQUEST} ${shortRequest(id)}`;
export const servedByRequest = (id: string) => `Served by request ${shortRequest(id)}`;
export const REQUEST_LINK = "What this request served";
export const LOOK_FOR_REQUEST = "Look for a request with this id";
export const REQUEST_LOADING = "Loading what this request served";
export const REQUEST_NOTHING = "This request served nothing that was recorded.";
export const REQUEST_FAILED = "The request could not be read.";
export const RETRY = "Retry";
export const REQUEST_RELEASE_BEHIND =
  "This server is a release behind and cannot show what a request served yet. Try again after the upgrade.";
/** What Back names on the page a chip of a request's or a run's read list opens. */
export const BACK_TO_REQUEST = "the request";
export const BACK_TO_RUN = "the run";

export const OPEN_SKILL = "Open this skill";
export const RUNS_SERVED_THIS = "Runs that were served this";
export const servedChip = (key: string) => `Served: ${key}`;
export const stopFiltering = (key: string) => `Stop filtering by ${key}`;

export const SHOW_MORE_REVISIONS = "Show more revisions";
export const EARLIER_END_DATE = "Set an earlier end date to see older ones.";
export const SERVED_BEFORE = "Served before";
export const REPORTED = "Reported";
export const RESOLVED_HERE = "Resolved here";
/** The server cut the item's served versions before it listed them: no larger page reaches past the cut. */
export const VERSIONS_CUT =
  "The oldest served versions in this window were cut from this read. Choose a shorter window to see every revision in it.";

export const RUNS_OF_REVISION = "Runs of this revision";
export const REVISION_RUNS_RELEASE_BEHIND =
  "This server is a release behind and cannot list the runs of a revision yet. Try again after the upgrade.";
