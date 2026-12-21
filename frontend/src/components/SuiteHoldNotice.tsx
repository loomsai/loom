// What a write refused by a required regression suite (409 `CHECKS_REQUIRED`) shows beside
// the form that sent it: the held key or document address, the suite, its state and the
// content hash results are recorded under. Every value in the notice is the refusal's:
// the notice itself reads nothing. The cases of the held text are read when an
// administrator opens them under it.
import { lazy, type MouseEvent, Suspense, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { Scope } from "../api";
import type { SuiteTarget } from "../api/suiteResults";
import { docsUrl } from "../lib/docsLinks";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isModifiedClick } from "../lib/graphLink";
import { isRecord } from "../lib/guards";
import { navigationHref, useStore } from "../lib/state";
import { SHOW_CASES, showCasesOf } from "../lib/suiteCaseWords";
import { suitesCollection, suitesQuery } from "../lib/suitesPlace";
import { heldWords } from "../views/admin/ProposalChecksCell";
import { CopyButton } from "./CopyButton";
import { Alert } from "./ui/Alert";
import { ExternalLink } from "./ui/ExternalLink";
import { Loading } from "./ui/Loading";

// On demand: the panel and its table load when the cases are opened, not with the pages
// that draw the notice.
const HeldSuiteCases = lazy(() => import("./SuiteChecksPanel").then((m) => ({ default: m.HeldSuiteCases })));

/** The first key or document a refusal holds, as `server/core/errors.py::ChecksRequiredError`
 *  serves it. */
export interface SuiteHold {
  /** "" for a held document. */
  memoryKey: string;
  /** The held document's address; "" for a memory key. */
  sourceUri: string;
  suite: string;
  revision: number;
  /** "" for a token narrowed below the namespace, which is served no state. */
  state: string;
  /** The deciding set's cases; null when the refusal served none. */
  counts: { passed: number; failed: number; unavailable: number; drifted: number } | null;
  /** "" when the refusal served no hash: `message` then names the read that answers it. */
  contentSha256: string;
  /** Every key or document the write held, the first included. */
  total: number;
  /** The server's sentence. */
  message: string;
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");

/** The hold a failed write answered with, or null for any other failure and for a refusal
 *  whose `held` list does not start with a held key or document: the caller then shows the
 *  error line. */
export function suiteHold(err: unknown): SuiteHold | null {
  if (!(err instanceof ApiError) || err.code !== "CHECKS_REQUIRED") return null;
  const { held, held_total: total } = err.detail;
  const first: unknown = Array.isArray(held) ? held[0] : null;
  if (!isRecord(first)) return null;
  const { memory_key, source_uri, suite, revision, state, passed, failed, unavailable, drifted, content_sha256 } =
    first;
  if (!(text(memory_key) || text(source_uri)) || !text(suite)) return null;
  const counted = typeof passed === "number" && typeof failed === "number" && typeof unavailable === "number";
  return {
    memoryKey: text(memory_key),
    sourceUri: text(source_uri),
    suite: text(suite),
    revision: typeof revision === "number" ? revision : 0,
    state: text(state),
    // A server a release behind serves no `drifted`: no case drifted.
    counts: counted ? { passed, failed, unavailable, drifted: typeof drifted === "number" ? drifted : 0 } : null,
    contentSha256: text(content_sha256),
    total: typeof total === "number" ? total : 1,
    message: err.serverMessage,
  };
}

const MONO = "break-all font-mono text-text";

/** The cases of a held text behind a disclosure: how the suite went for the hash the hold
 *  names, case by case. Closed, nothing is mounted and nothing is read; closing unmounts
 *  the cases, and opening them again reads again. `of` ends the button's name: the suite,
 *  or in a list of files the file's address, since two files can share a suite. */
export function HeldCases({
  scope,
  target,
  contentSha256,
  of,
  onOpenChange,
}: {
  scope: Scope;
  target: SuiteTarget;
  contentSha256: string;
  of: string;
  onOpenChange?: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const panel = useId();
  return (
    <div className="space-y-2">
      {/* The text stays as it is when open: the chevron and aria-expanded say the state. */}
      <Button
        ref={button}
        type="empty"
        htmlType="button"
        iconLeft={open ? "chevron-down" : "chevron-right"}
        aria-label={showCasesOf(of)}
        aria-expanded={open}
        aria-controls={open ? panel : undefined}
        onClick={() => {
          setOpen(!open);
          onOpenChange?.(!open);
        }}
      >
        {SHOW_CASES}
      </Button>
      {open && (
        <Suspense fallback={<Loading layout="inline" label="Loading suite checks" />}>
          <HeldSuiteCases
            scope={scope}
            target={target}
            contentSha256={contentSha256}
            id={panel}
            refocus={() => button.current?.focus()}
          />
        </Suspense>
      )}
    </div>
  );
}

/** The refusal beside its form. `scope`: where the held key or document lives. `admin`: the
 *  reader administers that namespace. The next act is theirs, the suite's page opens for
 *  them and the cases are offered under the notice when a page shows that namespace's
 *  suites: it is the page's namespace, or a shared collection, whose suites open at an
 *  address of their own. `retry` names the form's act. */
export function SuiteHoldNotice({
  hold,
  scope,
  admin,
  retry,
}: {
  hold: SuiteHold;
  scope: Scope;
  admin: boolean;
  retry: "save" | "restore" | "add";
}) {
  const navigate = useStore((s) => s.navigate);
  const pageNamespace = useStore((s) => s.identity?.namespace);
  const { suite, sourceUri } = hold;
  const collection = suitesCollection(scope.namespace);
  // An in-app navigation that names another memory namespace does not switch the page's:
  // a hold there has no page to open.
  const opens = !pageNamespace || scope.namespace === pageNamespace || collection !== null;
  const acts = admin && opens;
  const query = suitesQuery(collection, { suite });
  const words = heldWords({ state: hold.state, ...hold.counts });
  // Results cannot clear a drifted case: only a publish that pins the current evidence
  // does, and it writes a revision whose results are the ones that count.
  const repin = (hold.counts?.drifted ?? 0) > 0;
  const more = hold.total - 1;
  const [one, many] = sourceUri ? ["document is", "documents are"] : ["key is", "keys are"];
  const notice = (
    <Alert
      role="alert"
      state="warning"
      size="small"
      text={
        <div className="flex flex-col gap-1.5">
          <strong>Held by a required regression suite</strong>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className={MONO}>{sourceUri || hold.memoryKey}</span>
            <span>
              Suite <span className={MONO}>{suite}</span>, revision {fmtInt(hold.revision)}
            </span>
            {words && <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />}
          </div>
          {hold.contentSha256 ? (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span>Content hash</span>
              <span className={MONO}>{hold.contentSha256}</span>
              <CopyButton text={hold.contentSha256} label="Copy hash" className="shrink-0" />
            </div>
          ) : (
            <p className="m-0">{hold.message}</p>
          )}
          {more > 0 && (
            <p className="m-0">
              {fmtInt(more)} more {more === 1 ? one : many} held
            </p>
          )}
          {acts ? (
            // A div: Click UI draws the external link's icon as one.
            <div>
              {/* Results for a document are recorded with its address in place of a key. */}
              {repin && "Pin the current evidence on the suite's page first: that publish writes a new revision. "}
              Record passing results for this hash{repin && " at the new revision"} from a runner
              {sourceUri ? ", under the document's address" : ""}, then {retry} again.{" "}
              <Link
                href={navigationHref("admin:suites", query)}
                size="sm"
                onClick={(e: MouseEvent) => {
                  if (isModifiedClick(e)) return;
                  e.preventDefault();
                  navigate("admin:suites", { query });
                }}
              >
                Open suite {suite}
              </Link>{" "}
              <ExternalLink href={docsUrl("features/regression-suites.md", "record-results-from-a-runner")} size="sm">
                How a runner records results
              </ExternalLink>
            </div>
          ) : (
            <p className="m-0">
              {repin
                ? "An administrator of the namespace pins the suite's current evidence, then records passing results for this hash at the new revision."
                : "An administrator of the namespace records passing results for this hash."}{" "}
              Then {retry} again.
            </p>
          )}
        </div>
      }
    />
  );
  return (
    <div className="space-y-2">
      {notice}
      {/* Beside the alert, not in it: a table read later is not part of what the alert
          said. Keyed by the held text, so a second refusal for other text starts closed. */}
      {acts && hold.contentSha256 && (
        <HeldCases
          key={`${sourceUri ? "document" : "key"}:${sourceUri || hold.memoryKey}:${hold.contentSha256}`}
          scope={scope}
          target={sourceUri ? { sourceUri } : { memoryKey: hold.memoryKey }}
          contentSha256={hold.contentSha256}
          of={suite}
        />
      )}
    </div>
  );
}
