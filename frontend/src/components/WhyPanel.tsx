import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { readChain, type ChainEdge, type ChainNode, type MemoryChain } from "../api/chain";
import { errorLine } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useAbortableEffect } from "../lib/hooks";
import { OPEN, rowNames } from "../lib/upstream";
import { SectionEmpty } from "./SectionEmpty";
import { SkeletonText } from "./Skeleton";
import type { OpenRow } from "./UpstreamChangesSection";
import { LoadingSkeleton, SectionHeading } from "./ui";

type Scope = { org: string; namespace: string };
type Read =
  | { status: "loading" }
  | { status: "none" }
  | { status: "failed"; line: string }
  | { status: "done"; chain: MemoryChain };

const LOADING: Read = { status: "loading" };
// The edges the panel follows from the row; a row further out opens with its own Why.
const DEPTH = 3;

// `not_shown` counts the keys the caller cannot read and those with no live row (deleted, or
// linked before anyone wrote them) alike, so the words name both.
const notShownLine = (n: number) =>
  n === 1
    ? `${n.toLocaleString()} linked row you cannot read or that does not exist`
    : `${n.toLocaleString()} linked rows you cannot read or that do not exist`;

/** The end of an edge further from the row, which Open opens: never the row itself. */
function farEnd(edge: ChainEdge, nodes: Map<string, ChainNode>): ChainNode | undefined {
  const from = nodes.get(edge.from_key);
  const to = nodes.get(edge.to_key);
  const far = from && to && from.hop > to.hop ? from : to;
  return far && far.hop > 0 ? far : undefined;
}

/**
 * The drawer's Why section: the edges around a memory as the server's sentences, newest
 * first, with what it rests on and the evidence about it (`memory.chain` why), or, with
 * **Show what rests on it** pressed, what rests on it (impact). Suggestions come apart,
 * never as an edge. Linked rows the caller cannot read, or that do not exist, are only
 * counted. It reads when its disclosure opens, which mounts it, and again on the toggle or
 * Retry.
 */
export function WhyPanel({ scope, memoryKey, onOpen }: { scope: Scope; memoryKey: string; onOpen: OpenRow }) {
  const headingId = useId();
  const [impact, setImpact] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const direction = impact ? "impact" : "why";
  // The read asked for, and the one `answered` holds: compared in render, so a press of the
  // toggle never shows the other direction's answer.
  const asked = `${scope.org}/${scope.namespace}/${memoryKey}/${direction}/${attempt}`;
  const [answered, setAnswered] = useState<{ asked: string; read: Read } | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      let read: Read;
      try {
        read = { status: "done", chain: await readChain(scope, memoryKey, { direction, depth: DEPTH, signal }) };
      } catch (err) {
        // The op's own 404 for a key with no live row carries its code; a route the server
        // does not serve carries none, so an older server still reads as a failure.
        read =
          err instanceof ApiError && err.code === "NOT_FOUND"
            ? { status: "none" }
            : { status: "failed", line: errorLine(err, { read: true }) };
      }
      if (live()) setAnswered({ asked, read });
    },
    [asked],
  );

  const read = answered?.asked === asked ? answered.read : LOADING;
  return (
    <section aria-labelledby={headingId}>
      <SectionHeading
        id={headingId}
        level={3}
        focusable
        label={impact ? "What rests on it" : "Why"}
        actions={
          <Button
            type="secondary"
            htmlType="button"
            aria-pressed={impact}
            className="tune-toggle"
            onClick={() => setImpact((v) => !v)}
          >
            Show what rests on it
          </Button>
        }
      />
      {read.status === "loading" && (
        <LoadingSkeleton label="Reading the chain">
          <SkeletonText lines={3} />
        </LoadingSkeleton>
      )}
      {read.status === "none" && <SectionEmpty>This memory has no live row, so it has no chain.</SectionEmpty>}
      {read.status === "failed" && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
          <p role="alert" className="m-0">
            The chain could not be read. {read.line}
          </p>
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              // The button leaves with the failure: the focus waits on the heading.
              document.getElementById(headingId)?.focus();
              setAttempt((n) => n + 1);
            }}
          >
            Retry
          </Button>
        </div>
      )}
      {read.status === "done" && <Chain chain={read.chain} impact={impact} onOpen={onOpen} />}
    </section>
  );
}

function Chain({ chain, impact, onOpen }: { chain: MemoryChain; impact: boolean; onOpen: OpenRow }) {
  const { edges, suggested, not_shown: notShown, cut } = chain;
  const nodes = new Map(chain.nodes.map((n) => [n.memory_key, n]));
  return (
    <div className="space-y-3 text-xs">
      {edges.length > 0 ? (
        <ul className="space-y-1.5">
          {edges.map((edge) => {
            const far = farEnd(edge, nodes);
            const row = far?.rows[0];
            return (
              <li key={`${edge.from_key}\u0000${edge.to_key}\u0000${edge.relation}`} className="flex items-start gap-2">
                <span className="min-w-0 flex-1 text-text wrap-anywhere">{edge.sentence}</span>
                {far && row && (
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={rowNames.open(far.memory_key)}
                    onClick={() =>
                      onOpen({
                        key: far.memory_key,
                        agent: row.agent,
                        user_id: row.user_id,
                        session_id: row.session_id,
                      })
                    }
                  >
                    {OPEN}
                  </Button>
                )}
              </li>
            );
          })}
        </ul>
      ) : (
        <SectionEmpty>
          {notShown > 0
            ? `The only links lead to rows you cannot read or that do not exist (${notShown.toLocaleString()}).`
            : impact
              ? "Nothing rests on this yet."
              : "Nothing this rests on yet."}
        </SectionEmpty>
      )}
      {suggested.length > 0 && (
        <div>
          <SectionHeading level={4} label="Suggested (not accepted)" />
          <ul className="space-y-1.5 text-text-muted">
            {suggested.map((s) => (
              <li key={s.suggestion_id} className="wrap-anywhere">
                {s.sentence}
              </li>
            ))}
          </ul>
        </div>
      )}
      {edges.length > 0 && notShown > 0 && <p className="m-0 text-text-muted">{notShownLine(notShown)}</p>}
      {cut && <p className="m-0 text-text-muted">Showing part of a longer chain; open a row to follow it further.</p>}
    </div>
  );
}
