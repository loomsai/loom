import { useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Switch } from "@clickhouse/click-ui/Switch";
import type { AnchorOut, DocumentAnchors } from "../../api/knowledge";
import { documentAnchors, setAutoAnchors } from "../../api/livingDocs";
import { docsText, type DocsTextKey, shortCommit } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { type WriteConflict, conflictOf, overRevision } from "../../lib/guardedWrite";
import { useAbortableEffect } from "../../lib/hooks";
import { NotAppliedError, requireApplied } from "../../lib/notApplied";
import { anchorWarningLine } from "../../lib/storedWarnings";
import { stateWord } from "../../lib/trust";
import { Alert, Loading } from "../ui";
import { WriteConflictNotice } from "../WriteConflictNotice";
import { FoldedPanel } from "./FoldedPanel";

const OFF_BY: Record<string, DocsTextKey> = {
  repository: "ui.covers.off_by.repository",
  excluded_path: "ui.covers.off_by.excluded_path",
  namespace: "ui.covers.off_by.namespace",
  document: "ui.covers.off_by.document",
  frontmatter: "ui.covers.off_by.frontmatter",
};

/** What the anchor resolved to, for a caller who reads the repository: `path#name:start-end`,
 *  or the path of a file or glob. Never drawn from blanked details. */
export function resolvedPlace(a: AnchorOut): string {
  if (!a.code_details) return docsText("ui.covers.hidden");
  if (!a.path) return "";
  const name = a.name ? `#${a.name}` : "";
  const lines = a.start_line ? `:${a.start_line}-${a.end_line || a.start_line}` : "";
  return `${a.path}${name}${lines}`;
}

/** Whether the anchor follows code changes, and if not why it only says what it covers. */
export function trackingLine(a: AnchorOut, automatic: DocumentAnchors["automatic"]): string {
  if (a.tracks) return a.anchored_commit ? docsText("ui.covers.tracks", { c: shortCommit(a.anchored_commit) }) : "";
  if (a.coverage_only === "glob") return docsText("ui.covers.glob");
  if (a.coverage_only === "file_no_names") return docsText("ui.covers.file_no_names");
  if (a.coverage_only !== "auto_off") return "";
  const offBy = automatic?.off_by ?? "";
  if (offBy === "excluded_path") return docsText("ui.covers.excluded");
  return docsText("ui.covers.auto_off", { off_by: OFF_BY[offBy] ? docsText(OFF_BY[offBy]) : offBy });
}

/** The document's own automatic-anchor switch as the outline shows it: off when the document
 *  turned them off, on when they are allowed or only its frontmatter turns them off; null when
 *  a wider switch (its repository, an excluded path, its namespace) or a missing repository
 *  hides it. */
export function documentSwitch(automatic: DocumentAnchors["automatic"]): boolean | null {
  if (!automatic) return null;
  if (automatic.allowed || automatic.off_by === "frontmatter") return true;
  return automatic.off_by === "document" ? false : null;
}

/** "Automatic anchors for this document": `knowledge.update_metadata` with `auto_anchors`,
 *  over the revision the view read. A known viewer sees it disabled with the role it needs. */
function AutoAnchorsSwitch({
  place,
  sourceUri,
  revision,
  writeReason,
  onReload,
  on,
  onSaved,
}: CoversPanelProps & {
  on: boolean;
  onSaved: () => void;
}) {
  const id = useId();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // A flip an older server answered without the switch: it shows what is stored.
  const [unapplied, setUnapplied] = useState("");
  const [conflict, setConflict] = useState<WriteConflict | null>(null);
  const flip = async (next: boolean) => {
    setBusy(true);
    setError("");
    setUnapplied("");
    setConflict(null);
    try {
      const answer = await setAutoAnchors(place, sourceUri, { auto_anchors: next, ...overRevision(revision) });
      requireApplied("knowledge.update_metadata", answer, ["auto_anchors"], {
        labels: { auto_anchors: docsText("ui.covers.auto_anchors") },
      });
      const conflicted = conflictOf(sourceUri, answer);
      if (conflicted) setConflict(conflicted);
      else onSaved();
    } catch (e) {
      if (e instanceof NotAppliedError) setUnapplied(e.message);
      else setError(errorLine(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-1">
      <Switch
        checked={on}
        onCheckedChange={(v) => void flip(v === true)}
        disabled={busy || writeReason !== null}
        aria-describedby={writeReason === null ? `${id}-hint` : `${id}-hint ${id}-why`}
        label={docsText("ui.covers.auto_anchors")}
        orientation="horizontal"
        dir="start"
      />
      <p id={`${id}-hint`} className="m-0 text-text-muted">
        {docsText("ui.covers.auto_anchors_hint")}
      </p>
      {writeReason !== null && (
        <p id={`${id}-why`} className="m-0 text-text-muted">
          {writeReason}
        </p>
      )}
      {unapplied && <Alert role="status" state="warning" size="small" text={unapplied} />}
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {conflict && (
        <WriteConflictNotice
          act="edit"
          conflict={conflict}
          onReload={() => {
            setConflict(null);
            onReload();
          }}
        />
      )}
    </div>
  );
}

function AnchorRow({ anchor, automatic }: { anchor: AnchorOut; automatic: DocumentAnchors["automatic"] }) {
  const place = resolvedPlace(anchor);
  const tracking = trackingLine(anchor, automatic);
  return (
    <li className="space-y-0.5 border-b border-border py-2 last:border-b-0">
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={docsText(`ui.channel.${anchor.channel}`)} state="neutral" size="sm" />
        <code className="text-text">{anchor.declared}</code>
        <span className="text-text-muted">{stateWord(anchor.state)}</span>
      </div>
      {anchor.section && <p className="m-0 text-text-muted">{anchor.section}</p>}
      {place && <p className={`m-0 text-text-muted ${anchor.code_details ? "font-mono" : ""}`}>{place}</p>}
      {tracking && <p className="m-0 text-text-muted">{tracking}</p>}
    </li>
  );
}

type Read = DocumentAnchors | { error: unknown } | null;

function Covers(props: CoversPanelProps) {
  const { place, sourceUri, revision } = props;
  const [read, setRead] = useState<Read>(null);
  // Bumped after the switch saves. The outline is read again then, and when the view reads
  // another revision.
  const [reads, setReads] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await documentAnchors(place, sourceUri, { signal });
        if (live()) setRead(answer);
      } catch (error) {
        if (live()) setRead({ error });
      }
    },
    [place.org, place.namespace, sourceUri, revision, reads],
  );
  if (read === null) return <Loading label={docsText("ui.covers.title")} className="h-12" />;
  if ("error" in read) return <p className="m-0 text-xs text-danger">{errorLine(read.error)}</p>;
  // A server that serves no anchors says nothing of them, rather than "no anchors".
  if (!read.found || read.document_anchors === undefined) return null;
  const anchors = [...(read.sections ?? []).flatMap((s) => s.anchors ?? []), ...(read.document_anchors ?? [])];
  const warnings = read.anchor_warnings ?? [];
  const own = documentSwitch(read.automatic);
  return (
    <div className="space-y-2 text-xs">
      {own !== null && <AutoAnchorsSwitch {...props} on={own} onSaved={() => setReads((n) => n + 1)} />}
      {read.anchors_current === false && <p className="m-0 text-text-muted">{docsText("ui.covers.updating")}</p>}
      {anchors.length === 0 ? (
        <p className="m-0 text-text-muted">{docsText("ui.covers.empty")}</p>
      ) : (
        <ul className="m-0 list-none p-0">
          {anchors.map((a) => (
            <AnchorRow key={a.anchor_key} anchor={a} automatic={read.automatic} />
          ))}
        </ul>
      )}
      {warnings.length > 0 && (
        <>
          <h4 className="m-0 text-xs font-semibold text-text">{docsText("ui.covers.warnings")}</h4>
          <ul className="m-0 list-disc space-y-1 pl-5">
            {warnings.map((w) => (
              <li key={`${w.code}:${w.section ?? ""}:${w.declared ?? ""}`}>{anchorWarningLine(w)}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

export interface CoversPanelProps {
  place: { org: string; namespace: string };
  sourceUri: string;
  /** The revision the view read; 0 for a document no `expected_revision` names. */
  revision: number;
  /** `needsRole("writer", namespace)` for a known viewer, else null. */
  writeReason: string | null;
  /** Reads the document again, after a write since the view read it refused the switch. */
  onReload: () => void;
}

/** The code the document says it describes: the document's own automatic-anchor switch, each
 *  anchor with its channel, what it resolved to (for a reader of the repository), its state
 *  and whether it tracks code changes; the anchor warnings; and, with no anchor, how to give
 *  it one. Read on first open. */
export function CoversPanel(props: CoversPanelProps) {
  return (
    <FoldedPanel name="document_covers" label={docsText("ui.covers.title")}>
      {() => <Covers {...props} />}
    </FoldedPanel>
  );
}
