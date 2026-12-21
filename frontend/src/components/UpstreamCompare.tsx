import { useEffect, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemory, getMemoryById } from "../api";
import type { UpstreamChange } from "../api/upstream";
import { errorLine } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import {
  AFTER,
  BEFORE,
  goneSuccessor,
  lastTextLabel,
  NO_TEXT_THEN,
  nowTextLabel,
  READING,
  replacedWith,
  restedOn,
  retiredLine,
} from "../lib/upstream";
import { DiffView } from "./DiffView";
import { RevisionCompare } from "./RevisionCompare";
import { Alert } from "./ui";

type Read =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "read"; text: string; successor: string | null };
type Upstream = { org: string; namespace: string; agent: string; user_id: string; session_id: string };

/**
 * What changed under the rows that rest on an upstream, per change: a revised upstream's two
 * versions, Before and After, each with its writer and time in UTC as the tab prints times, or
 * its text now when its key held no live row while the rows rested on it; a replaced one's
 * text against what replaced it; a retired one's last text and who retired it. An expiry has
 * no Compare: its text did not change.
 */
export function UpstreamCompare({
  change: c,
  org,
  namespace,
  onOpenSuccessor,
}: {
  change: UpstreamChange;
  org: string;
  namespace: string;
  onOpenSuccessor: () => void;
}) {
  const upstream = { org, namespace, agent: c.agent, user_id: c.user_id, session_id: c.session_id };
  if (c.change === "revised" && c.version_then && c.version_now) {
    return (
      <RevisionCompare
        identity={upstream}
        memoryKey={c.key}
        versions={[c.version_then, c.version_now]}
        rows={[]}
        labelOf={(v) => (v === c.version_then ? BEFORE : v === c.version_now ? AFTER : null)}
        utc
      />
    );
  }
  return <TextCompare change={c} upstream={upstream} onOpenSuccessor={onOpenSuccessor} />;
}

/** The text the rows stood behind, and what replaced it when that is live and readable. A
 *  revised upstream with no version they stood behind (its key held no live row then) says
 *  so, then shows the text now. */
function TextCompare({
  change: c,
  upstream,
  onOpenSuccessor,
}: {
  change: UpstreamChange;
  upstream: Upstream;
  onOpenSuccessor: () => void;
}) {
  const [read, setRead] = useState<Read>({ state: "loading" });
  const { org, namespace, agent, user_id, session_id } = upstream;
  const noTextThen = c.change === "revised" && !c.version_then;
  const version = noTextThen ? c.version_now : c.version_then;
  const successorId = noTextThen ? null : (c.successor?.memory_id ?? null);
  useEffect(() => {
    let live = true;
    setRead({ state: "loading" });
    const id = { org, namespace, agent, user_id, session_id };
    Promise.all([
      getMemory(id, c.key, version ? { version } : {}),
      successorId ? getMemoryById(org, successorId, { omit_high_value: true }) : Promise.resolve(null),
    ])
      .then(([row, successor]) => {
        if (!live) return;
        setRead({
          state: "read",
          text: row.found ? formatValue(row.value) : "",
          successor: successor?.found ? formatValue(successor.value) : null,
        });
      })
      .catch((err: unknown) => {
        if (live) setRead({ state: "failed", message: errorLine(err, { read: true }) });
      });
    return () => {
      live = false;
    };
  }, [org, namespace, agent, user_id, session_id, c.key, version, successorId]);

  if (read.state === "loading")
    return (
      <p role="status" className="text-sm text-text-muted">
        {READING}
      </p>
    );
  if (read.state === "failed") return <Alert role="alert" state="danger" size="small" text={read.message} />;
  if (noTextThen)
    return (
      <div className="space-y-2 rounded-md bg-surface-2 p-2">
        <p className="m-0 text-sm">{NO_TEXT_THEN}</p>
        <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{nowTextLabel(c)}</p>
        <pre className="whitespace-pre-wrap break-words text-sm">{read.text}</pre>
      </div>
    );
  if (c.successor && read.successor !== null) {
    return (
      <div className="space-y-2 rounded-md bg-surface-2 p-2">
        <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">
          {restedOn(c.key)} →{" "}
          <Link component="button" type="button" size="sm" onClick={onOpenSuccessor}>
            {replacedWith(c.successor.key)}
          </Link>
        </p>
        <DiffView
          prev={read.text}
          next={read.successor}
          prevLabel={restedOn(c.key)}
          nextLabel={replacedWith(c.successor.key)}
        />
      </div>
    );
  }
  return (
    <div className="space-y-2 rounded-md bg-surface-2 p-2">
      <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{lastTextLabel(c)}</p>
      <pre className="whitespace-pre-wrap break-words text-sm">{read.text}</pre>
      <p className="m-0 text-sm">{c.change === "retired" ? retiredLine(c) : goneSuccessor(c.key)}</p>
    </div>
  );
}
