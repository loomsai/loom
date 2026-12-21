import { useCallback, useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { CodeRepoSummary } from "../../api/code";
import type { OpenDraft } from "../../api/documentDrafts";
import type { CheckStateOut, MarkOut, OpenDocument, PartOut, TextOwner } from "../../api/knowledge";
import { decisionConfirm, decisionParts } from "../../lib/decisionParts";
import { displayLink } from "../../lib/displayLink";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { docsText, shortCommit } from "../../lib/docsText";
import { declaration, markTone, onlyMissing, openParts, trustLabel } from "../../lib/trust";
import { Unavailable } from "../ui";
import { ExternalLink } from "../ui/ExternalLink";
import { DecisionPartList, DecisionStillAccurate, PARTS_SHOWN } from "./DecisionPartList";
import { type ConfirmMode, type ConfirmTarget, StillAccurateDialog } from "./StillAccurateDialog";
import { TextOwnerLink } from "./TextOwnerLink";

/** A text percent-encoded as the server encodes what it fills a link template with: every
 *  character but letters, digits and `-._~`. */
const encoded = (text: string) =>
  encodeURIComponent(text).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);

/** View change: the changed file on the code host at the part's latest commit, from the
 *  repository's document link template (`{commit}`, `{branch}`, `{path}`, each path segment
 *  percent-encoded), which links a file at a commit; null when the caller cannot read the
 *  change or no part's repository has such a template. A template with `{doc_path}` links a
 *  page of the documentation site, not a commit's file. */
export function changeLink(mark: MarkOut, templateOf: (repo: string) => string): string | null {
  if (mark.cause !== "code" || !mark.change_readable) return null;
  for (const p of openParts(mark)) {
    const commit = p.latest_commit || mark.latest_commit;
    const path = p.place?.path || p.was?.path;
    const template = p.repo ? templateOf(p.repo) : "";
    if (!commit || !path || !template || template.includes("{doc_path}")) continue;
    const at = encoded(commit);
    const link = displayLink(
      template
        .replaceAll("{commit}", at)
        .replaceAll("{branch}", at)
        .replaceAll("{path}", path.split("/").map(encoded).join("/")),
    );
    if (link) return link;
  }
  return null;
}

/** The document link template of each repository the checks name, by id ("" for none):
 *  the check gives the repository's code namespace, `code.repos` its template. Read only
 *  while a check is given. */
export function useLinkTemplates(org: string, checks: readonly CheckStateOut[]): (repo: string) => string {
  const [rows, setRows] = useState<CodeRepoSummary[]>([]);
  const wanted = checks.length > 0;
  useEffect(() => {
    if (!wanted) return;
    let live = true;
    sharedCodeRepos(org)
      .then((r) => live && setRows(r))
      .catch(() => live && setRows([]));
    return () => {
      live = false;
    };
  }, [org, wanted]);
  return useCallback(
    (repo: string) => {
      const ns = checks.find((c) => c.repo === repo)?.code_namespace;
      return (ns && rows.find((r) => r.namespace === ns)?.documents?.link_template) || "";
    },
    [rows, checks],
  );
}

/** A section's name in the callout and the jump list: its address, or the document level. */
export const sectionName = (mark: Pick<MarkOut, "section">) => mark.section || docsText("ui.callout.document_level");

const channelWord = (p: PartOut) => (p.channel ? docsText(`ui.channel.${p.channel}`) : "");

/** The commits the change spans, and its author: only for a caller who reads the change. */
export function commitLine(mark: MarkOut): string {
  if (!mark.change_readable || !mark.latest_commit) return "";
  const c = shortCommit(mark.latest_commit);
  const commits =
    mark.first_commit && mark.first_commit !== mark.latest_commit
      ? docsText("ui.callout.commits", { first: shortCommit(mark.first_commit), c })
      : docsText("ui.callout.commit", { c });
  const author = mark.latest_commit_author ? docsText("ui.callout.by", { author: mark.latest_commit_author }) : "";
  return [commits, author].filter(Boolean).join(" ");
}

export interface MarkCalloutProps {
  mark: MarkOut;
  /** The callout's element id: the jump list moves focus to it. */
  id: string;
  target: ConfirmTarget;
  owner?: TextOwner | null;
  /** The change on the code host (`changeLink`), or null. */
  changeHref?: string | null;
  /** Why the caller cannot write the document: `needsRole("writer", …)` for a known viewer,
   *  else null. */
  writeReason: string | null;
  onUpload?: () => void;
  onReplace?: () => void;
  /** View source: opens a built-from mark's changed source in the Library. */
  onOpenSource?: OpenDocument;
  /** The document's open drafts (a writer's `open_drafts`) and how to open one's review:
   *  the callout of a section a draft clears offers Review the draft first. */
  openDrafts?: readonly OpenDraft[];
  onReviewDraft?: (draftId: string) => void;
  onConfirmed: () => void;
  onReload: () => void;
  /** Reads the document again keeping the view mounted, after a failed decision read or
   *  while the mark is behind a decision's version (Retry); default `onReload`. */
  onRetry?: () => void;
}

/**
 * One open mark, above its section: its class, the section, what changed (the server's
 * note), the anchors, the commits and their author, and what to do: View change, Fix in …,
 * and Still accurate, or Ignore the missing anchors for a mark whose every open part is
 * missing or unresolved. A built-from mark, at the document level, prints the server's note
 * on its sources and names none itself; View source opens its first changed source the
 * caller reads. A caller who cannot read the change gets the server's note on who can check
 * it in their place. When an open draft clears the section, Review the draft comes first.
 * A decision mark lists its parts as the reader may see them (`DecisionPartList`), each
 * readable one with Open decision, and offers Still accurate by `decisionConfirm`; a Retry
 * that reads every part moves the focus back to the callout.
 * Its region is named by the section, so the jump list's focus lands on a named place.
 */
export function MarkCallout({
  mark,
  id,
  target,
  owner,
  changeHref = null,
  writeReason,
  onUpload,
  onReplace,
  onOpenSource,
  openDrafts,
  onReviewDraft,
  onConfirmed,
  onReload,
  onRetry = onReload,
}: MarkCalloutProps) {
  const [confirming, setConfirming] = useState<ConfirmMode | null>(null);
  const region = useRef<HTMLElement>(null);
  // Set by Retry until its answer: the Retry buttons leave once every part is read and the
  // mark has caught up with the versions a 409 named, and the focus then goes to the
  // callout; otherwise a Retry button stays and keeps it.
  const retried = useRef(false);
  const decision = mark.cause === "decision";
  const parts = openParts(mark);
  const shown = parts.slice(0, PARTS_SHOWN);
  const commits = commitLine(mark);
  const missingOnly = onlyMissing(mark);
  const missing = parts.filter((p) => p.state === "missing" || p.state === "unresolved");
  // A source part has no declaration to list: the note names the sources the caller reads.
  const anchors = mark.cause === "code" ? shown : [];
  // A deleted source is no longer in the Library to open.
  const viewed = parts.find((p) => p.source?.readable && p.source.source_uri && p.state !== "deleted")?.source;
  const mode: ConfirmMode = missingOnly ? "ignore" : "confirm";
  // `clears_marks` names each section as the document's marks do, "" for the document level.
  const clearing = onReviewDraft ? openDrafts?.find((d) => d.clears_marks.includes(mark.section)) : undefined;
  const retry = () => {
    retried.current = true;
    onRetry();
  };
  useEffect(() => {
    if (!retried.current) return;
    retried.current = false;
    if (decisionParts(parts).unread.length === 0 && decisionConfirm(parts, target.org) !== "updating") {
      region.current?.focus();
    }
  }, [mark]);
  return (
    <section
      ref={region}
      id={id}
      aria-labelledby={`${id}-title`}
      tabIndex={-1}
      className="my-2 space-y-2 rounded-lg border border-border bg-surface-2 p-3 font-sans text-xs text-text focus:outline-2"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={trustLabel(mark)} state={markTone(mark)} size="sm" />
        <span id={`${id}-title`} className="font-semibold">
          {sectionName(mark)}
        </span>
      </div>
      {mark.note && <p className="m-0">{mark.note}</p>}
      {decision && <DecisionPartList mark={mark} id={`${id}-decisions`} onRetry={retry} />}
      {anchors.length > 0 && (
        <ul className="m-0 flex list-none flex-wrap gap-x-3 gap-y-1 p-0 text-text-muted">
          {anchors.map((p) => (
            <li key={p.key}>
              <code>{p.declared || p.key}</code>
              {channelWord(p) && <span> ({channelWord(p)})</span>}
            </li>
          ))}
          {parts.length > PARTS_SHOWN && (
            <li>{docsText("ui.callout.more", { n: String(parts.length - PARTS_SHOWN) })}</li>
          )}
        </ul>
      )}
      {commits && <p className="m-0 text-text-muted tabular">{commits}</p>}
      <div className="flex flex-wrap items-center gap-2">
        {clearing && onReviewDraft && (
          <Button type="primary" htmlType="button" onClick={() => onReviewDraft(clearing.draft_id)}>
            {docsText("ui.callout.review_draft")}
          </Button>
        )}
        {changeHref && (
          <ExternalLink href={changeHref} size="sm">
            {docsText("ui.callout.view_change")}
          </ExternalLink>
        )}
        {viewed?.source_uri && onOpenSource && (
          <Link
            component="button"
            type="button"
            size="sm"
            onClick={() => onOpenSource(viewed.source_uri ?? "", viewed.namespace || target.namespace)}
          >
            {docsText("ui.links.view_source")}
          </Link>
        )}
        <TextOwnerLink owner={owner} onUpload={onUpload} onReplace={onReplace} writeReason={writeReason} />
        {decision ? (
          <DecisionStillAccurate
            mark={mark}
            org={target.org}
            writeReason={writeReason}
            onConfirm={() => setConfirming("confirm")}
            onRetry={retry}
          />
        ) : (
          mark.change_readable && (
            <Unavailable reason={writeReason}>
              <Button type="secondary" htmlType="button" onClick={() => setConfirming(mode)}>
                {docsText(missingOnly ? "ui.callout.ignore_missing" : "ui.callout.still_accurate")}
              </Button>
            </Unavailable>
          )
        )}
      </div>
      {/* A decision mark's DecisionPartList says who can check what the reader cannot. */}
      {!decision && !mark.change_readable && mark.cannot_check_note && <p className="m-0">{mark.cannot_check_note}</p>}
      {missing.length > 0 && (
        <ul className="m-0 list-none space-y-1 p-0">
          {missing.map((p) => (
            <li key={p.key} className="flex flex-wrap items-center gap-2">
              <TextOwnerLink
                owner={owner}
                onUpload={onUpload}
                onReplace={onReplace}
                writeReason={writeReason}
                label={docsText("ui.callout.update_anchor")}
              />
              <code>{declaration(p)}</code>
            </li>
          ))}
        </ul>
      )}
      {confirming && (
        <StillAccurateDialog
          open
          onOpenChange={(open) => !open && setConfirming(null)}
          target={target}
          mark={mark}
          mode={confirming}
          onConfirmed={onConfirmed}
          onReload={() => {
            setConfirming(null);
            onReload();
          }}
        />
      )}
    </section>
  );
}
