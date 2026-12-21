import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { Identity } from "../../api";
import { COVERING_MAX, type CoveringRow, type KnowledgeCovering, knowledgeCovering } from "../../api/knowledgeCovering";
import { docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { isModifiedClick } from "../../lib/graphLink";
import { useAbortableEffect } from "../../lib/hooks";
import { isCollectionName } from "../../lib/namespace";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { loadHref, useStore } from "../../lib/state";
import { markTone, trustLabel } from "../../lib/trust";
import { SkeletonText } from "../Skeleton";
import { Alert } from "../ui/Alert";
import { Chip } from "../ui/Chip";
import { ExternalLink } from "../ui/ExternalLink";
import { LoadingSkeleton } from "../ui/Loading";
import { DraftFromCode } from "./DraftFromCode";

export type CoveringQuery = { path: string } | { symbol: string };

type Read =
  | { status: "loading" }
  | { status: "not_supported" }
  | { status: "failed"; line: string }
  | { status: "done"; answer: KnowledgeCovering };

/** A template's `code` spans as code, the rest as text. */
function withCode(text: string): ReactNode[] {
  return text.split("`").map((part, i) =>
    i % 2 === 1 ? (
      <code key={i} className="font-mono">
        {part}
      </code>
    ) : (
      part
    ),
  );
}

function anchorPhrase(row: CoveringRow): string {
  const a = row.anchor;
  if (a.kind === "symbol") {
    // `<path>#<name>` reads as its name, as `loom docs covering` prints it.
    const name = a.name || a.declared.slice(a.declared.lastIndexOf("#") + 1);
    return docsText("ui.covering.anchor.symbol", { name });
  }
  if (a.kind === "file") return docsText("ui.covering.anchor.file", { path: a.path || a.declared });
  return docsText("ui.covering.anchor.glob", { declared: a.declared });
}

/** Where a row's document opens in Documents: its collection, the page's namespace, or
 *  another namespace, which the link switches to. */
function libraryQuery(row: CoveringRow, here: string): { query: Record<string, string>; namespace?: string } {
  if (isCollectionName(row.namespace)) return { query: { collection: row.namespace, doc: row.source_uri } };
  if (row.namespace === here) return { query: { doc: row.source_uri } };
  return { query: { doc: row.source_uri }, namespace: row.namespace };
}

/** The row's location, linked to where its text is read: a repository's file at its code
 *  host (Documents does not show a repository's own files), else the document in
 *  Documents. A plain click opens a document of this page's namespace or a collection here;
 *  a document of another namespace loads the page there. */
function RowLocation({ row, here }: { row: CoveringRow; here: string }) {
  if (row.text_owner.kind === "repository") {
    return row.text_owner.link ? (
      <ExternalLink href={row.text_owner.link} size="sm">
        {row.location}
      </ExternalLink>
    ) : (
      <span className="text-text wrap-anywhere">{row.location}</span>
    );
  }
  const at = libraryQuery(row, here);
  const onClick = (e: MouseEvent<HTMLAnchorElement>) => {
    if (isModifiedClick(e) || at.namespace) return;
    e.preventDefault();
    useStore.getState().openDocument(row.source_uri, { collection: at.query.collection });
  };
  return (
    // The browser loads another namespace's document, and any modified click: as /library.
    <Link href={loadHref("knowledge", at.query, at.namespace)} size="sm" onClick={onClick}>
      <span className="wrap-anywhere">{row.location}</span>
    </Link>
  );
}

function Row({ row, here }: { row: CoveringRow; here: string }) {
  const mark = row.mark;
  return (
    <li className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <RowLocation row={row} here={here} />
        <Chip label={`${anchorPhrase(row)} (${docsText(`ui.channel.${row.anchor.channel}`)})`} mono outline />
        {mark && <Badge text={trustLabel(mark)} state={markTone(mark)} size="sm" />}
      </div>
      {mark?.note && <p className="whitespace-pre-wrap wrap-anywhere">{mark.note}</p>}
      {!row.in_hook && row.not_in_hook && (
        <p>{docsText("ui.covering.not_in_hook", { reason: docsText(`ui.covering.reason.${row.not_in_hook}`) })}</p>
      )}
    </li>
  );
}

/**
 * Explore's "Docs covering": the document sections that describe one file or one symbol of a
 * repository, nearest first, read when it mounts. A marked row shows its class and the mark's
 * note as served, and a row coding sessions' hooks do not offer says why. `identity` is the
 * person's own namespace, so that answer reads as their sessions' hook would; `repo` is any
 * of the repository's code namespaces. A server without the read says so. A file nothing
 * covers offers to draft a document of its directory or module (`DraftFromCode`).
 */
export function DocsCovering({
  identity,
  repo,
  query,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  repo: string;
  query: CoveringQuery;
}) {
  const { org, namespace } = identity;
  const target = "path" in query ? `path:${query.path}` : `symbol:${query.symbol}`;
  const [limit, setLimit] = useState(0);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<Read>({ status: "loading" });
  // The read asked for and the one `read` answers, compared in render: a new file or symbol
  // never shows the last one's rows, while Show all keeps them on screen until it answers.
  const place = JSON.stringify([org, namespace, repo, target]);
  const asked = `${place}|${limit}|${retry}`;
  const [answered, setAnswered] = useState({ place: "", asked: "", limit: 0 });
  // Show all unmounts its button when its answer lands: the focus goes to the rows.
  const list = useRef<HTMLUListElement>(null);
  const showingAll = useRef(false);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await knowledgeCovering(
          { org, namespace },
          query,
          { repo, ...(limit ? { limit } : {}) },
          signal,
        );
        if (live()) setRead({ status: "done", answer });
      } catch (err) {
        if (!live()) return;
        setRead(
          isOpAbsentNotMissing(err)
            ? { status: "not_supported" }
            : { status: "failed", line: errorLine(err, { read: true }) },
        );
      }
      if (live()) setAnswered({ place, asked, limit });
    },
    [asked],
  );

  const shown: Read = answered.place === place ? read : { status: "loading" };
  const busy = answered.asked !== asked;
  useEffect(() => {
    if (busy || !showingAll.current) return;
    showingAll.current = false;
    list.current?.focus();
  }, [busy]);
  if (shown.status === "loading")
    return (
      <LoadingSkeleton label={docsText("ui.covering.loading")}>
        <SkeletonText lines={1} />
      </LoadingSkeleton>
    );
  if (shown.status === "not_supported")
    return <Alert state="info" role="status" text={docsText("ui.covering.not_supported")} showIcon={false} />;
  if (shown.status === "failed")
    return (
      <div role="alert" className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        <span>{docsText("ui.covering.failed", { error: shown.line })}</span>
        <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
          {docsText("ui.covering.retry")}
        </Button>
      </div>
    );
  const { rows, total, checked } = shown.answer;
  const unknown = checked.reason === "unknown";
  const answeredLimit = (answered.place === place && answered.limit) || 10;
  return (
    <div className="flex flex-col gap-2 text-xs text-text-muted" aria-busy={busy || undefined}>
      {checked.note && <p className="wrap-anywhere">{checked.note}</p>}
      {rows.length === 0 && !unknown && (
        <p>
          {withCode(
            "path" in query
              ? docsText("ui.covering.empty_file")
              : docsText("ui.covering.empty_symbol", { name: query.symbol }),
          )}
        </p>
      )}
      {/* The one dashboard entry point that drafts a document from code: a file nothing covers. */}
      {rows.length === 0 && !unknown && "path" in query && (
        <DraftFromCode key={place} org={org} repo={repo} path={query.path} />
      )}
      {rows.length > 0 && (
        <ul ref={list} tabIndex={-1} className="flex flex-col gap-2">
          {rows.map((row) => (
            <Row
              key={`${row.namespace}|${row.source_uri}|${row.section}|${row.anchor.declared}`}
              row={row}
              here={namespace}
            />
          ))}
        </ul>
      )}
      {total > rows.length && answeredLimit < COVERING_MAX && (
        <div>
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              showingAll.current = true;
              setLimit(COVERING_MAX);
            }}
          >
            {docsText("ui.covering.show_all", { n: String(total) })}
          </Button>
        </div>
      )}
      {total > rows.length && answeredLimit >= COVERING_MAX && (
        <p>{docsText("ui.covering.nearest", { n: String(rows.length), total: String(total) })}</p>
      )}
    </div>
  );
}
