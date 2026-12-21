import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type CodeRepoSummary, listCodeRepos } from "../api";
import {
  listLegalHolds,
  placeLegalHold,
  updateLegalHold,
  type HoldTargetInput,
  type LegalHold,
} from "../api/legalHolds";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { Alert, ChoiceGroup } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { errorLine } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isWorkerSource, type KnowledgeSource } from "../lib/knowledgeSources";
import { conflictsLine, MIRROR_KEPT, MIRROR_SYNCED_MODES } from "../lib/legalHolds";

const REASON_MAX = 500;

export const PLACE_BODY =
  "While on legal hold, nobody can delete or move these documents, and retention, store deletions and exclusion rules wait until the hold is released. Erasures skip them and finish when it is released. They stay searchable. Only namespace admins see that they are on hold.";
export const NOT_IN_RELEASE =
  "This Loom release can read and release legal holds but not place them; a later release turns placement on.";
export const NOT_READY =
  "Legal holds can be placed once every Loom server runs this release. Try again in a few minutes.";
export const TARGETS_NOT_READY =
  "A hold on a mirrored source or a repository's documents can be placed once every Loom server runs this release. Try again in a few minutes.";

/** A placement refusal in the dialog's words. `blocks`: the refusal replaces **Place**,
 *  the coverage step kept. The server's message is never shown for `table_ttl`: it names
 *  a request field. */
export function placeErrorCopy(err: unknown): { text: string; blocks: boolean } {
  if (!(err instanceof ApiError)) return { text: errorLine(err), blocks: false };
  const reason = err.detail.reason;
  if (err.code === "PRECONDITION_FAILED" && reason === "holds_not_in_release")
    return { text: NOT_IN_RELEASE, blocks: true };
  if (err.code === "OVERLOADED" && reason === "holds_not_ready") return { text: NOT_READY, blocks: true };
  if (err.code === "OVERLOADED" && reason === "rollout_incomplete") return { text: TARGETS_NOT_READY, blocks: false };
  if (err.code === "OVERLOADED") return { text: "Loom is busy. Try again in a minute.", blocks: false };
  if (err.code === "HOLDS_UNREADABLE") {
    return { text: "Loom couldn't read this namespace's legal holds. Try again in a minute.", blocks: false };
  }
  if (reason === "hold_limit") {
    return {
      text: "This namespace has 200 active legal holds, the most it takes. Release one, or add targets to an existing hold.",
      blocks: false,
    };
  }
  if (reason === "target_limit") {
    return {
      text: "A legal hold takes up to 500 targets. Add a source instead of its documents, or place a second hold for the same matter.",
      blocks: false,
    };
  }
  if (reason === "table_ttl" && err.detail.ttl === "namespace") {
    const days = Number(err.detail.retention_days) || 0;
    return {
      text: `This namespace deletes documents after ${days} days (namespace retention), which can't honour a legal hold. Turn namespace retention off first, or use a source's retention.`,
      blocks: false,
    };
  }
  if (reason === "table_ttl") {
    return {
      text: "This deployment deletes documents or their chunks by age, which can't honour a legal hold. An operator unsets LOOM_RETENTION_DOCUMENTS_DAYS and LOOM_RETENTION_CHUNKS_DAYS first.",
      blocks: false,
    };
  }
  return { text: errorLine(err), blocks: false };
}

/** Whether the sync writes `s` into the namespace's mirror, as the server's
 *  `mirror_synced` reads it: a mirrored folder-store source, or a person's connected
 *  page or project source. */
function mirrorSynced(s: KnowledgeSource): boolean {
  if (isWorkerSource(s) || s.access !== "mirrored") return false;
  return (MIRROR_SYNCED_MODES[s.kind] ?? []).includes(s.credential_mode);
}

/** Whether a hold can name `s`, as the server's `holdable` reads it (it refuses any other
 *  with `source_not_held`): a source whose copies live in the namespace, or in its mirror.
 *  Another's copies live elsewhere. */
function holdable(s: KnowledgeSource): boolean {
  return (s.credential_mode === "shared" && s.access === "namespace" && !isWorkerSource(s)) || mirrorSynced(s);
}

function sourceLabel(s: KnowledgeSource): string {
  if (!holdable(s)) return `${s.name} (its copies live elsewhere)`;
  return mirrorSynced(s) ? `${s.name} (copies in the mirror)` : s.name;
}

/** A repository whose document set lives in the namespace: what a `repository` target
 *  names. */
export interface HeldRepository {
  id: string;
  name: string;
  documents: number;
}

/** The repositories whose document sets live in `namespace`, once each, by name. */
export function repositoriesIn(rows: readonly CodeRepoSummary[], namespace: string): HeldRepository[] {
  const out = new Map<string, HeldRepository>();
  for (const r of rows) {
    const docs = r.documents;
    if (!docs?.repo_id || docs.namespace !== namespace || out.has(docs.repo_id)) continue;
    out.set(docs.repo_id, { id: docs.repo_id, name: r.repo_key || r.repo, documents: docs.count });
  }
  return [...out.values()].sort((a, b) => a.name.localeCompare(b.name));
}

/** "Covers 38 documents: weekly-planning 31, acme/handbook 12, 7 documents"; a mirrored
 *  source reads "drive: copies in the mirror are kept (not counted)". `names`: a
 *  repository's name by its id. */
export function coverageLine(hold: LegalHold, names: Readonly<Record<string, string>> = {}): string {
  const docs = hold.coverage.filter((c) => c.target.startsWith("document:")).reduce((n, c) => n + c.documents, 0);
  const kept = MIRROR_KEPT.toLowerCase();
  const parts = hold.coverage.flatMap((c) => {
    if (c.target.startsWith("source:")) {
      const name = c.target.slice("source:".length);
      if (c.mirrored && c.documents === 0) return [`${name}: ${kept}`];
      return [`${name} ${c.documents.toLocaleString()}${c.mirrored ? ` (${kept})` : ""}`];
    }
    if (c.target.startsWith("repository:")) {
      const id = c.target.slice("repository:".length);
      return [`${names[id] ?? `repository ${id}`} ${c.documents.toLocaleString()}`];
    }
    return [];
  });
  if (docs) parts.push(`${docs.toLocaleString()} document${docs === 1 ? "" : "s"}`);
  const total = `Covers ${hold.documents.toLocaleString()} document${hold.documents === 1 ? "" : "s"}`;
  return parts.length ? `${total}: ${parts.join(", ")}` : total;
}

/** What the dialog starts from: one document or source (its menu), or a hold whose
 *  targets it adds to (the hold panel). Neither: a new hold from the page. */
export interface PlaceFrom {
  kind: "source" | "document";
  value: string;
  /** The document's title or the source's name. */
  title: string;
}

/**
 * New legal hold: the matter, the served sources and the document addresses it preserves,
 * the coverage a dry run answers, then the placement. From a document or source menu it
 * places a new hold on that one target or adds it to an active hold; from a hold panel it
 * adds targets to that hold.
 */
export function PlaceLegalHoldDialog({
  org,
  namespace,
  from,
  addTo,
  onClose,
  onPlaced,
}: {
  org: string;
  namespace: string;
  from?: PlaceFrom;
  addTo?: LegalHold;
  onClose: () => void;
  onPlaced: (hold: LegalHold) => void;
}) {
  const [reason, setReason] = useState("");
  const [sources, setSources] = useState<KnowledgeSource[] | null>(null);
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set());
  const [repositories, setRepositories] = useState<HeldRepository[]>([]);
  const [pickedRepos, setPickedRepos] = useState<ReadonlySet<string>>(new Set());
  const [addresses, setAddresses] = useState("");
  // From a menu: "new", or the id of the active hold the target joins.
  const [choice, setChoice] = useState<string>("new");
  const [holds, setHolds] = useState<LegalHold[] | null>(null);
  const [coverage, setCoverage] = useState<LegalHold | null>(null);
  const [line, setLine] = useState<string | null>(null);
  const [blocked, setBlocked] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const mounted = useMounted();
  const id = useId();
  const scope = { org, namespace };

  useAbortableEffect(
    (signal, live) => {
      if (from) {
        listLegalHolds(scope, { limit: 200 }, { signal })
          .then((r) => live() && setHolds(r.holds.filter((h) => h.state === "active")))
          .catch(() => live() && setHolds([]));
        return;
      }
      listKnowledgeSources(scope, { signal })
        .then((r) => live() && setSources(r.sources))
        .catch(() => live() && setSources([]));
      // A namespace that holds no repository's documents offers none; nor does a failed read.
      listCodeRepos(org, { signal })
        .then((rows) => live() && setRepositories(repositoriesIn(rows, namespace)))
        .catch(() => live() && setRepositories([]));
    },
    [org, namespace, from?.kind, from?.value],
  );

  const targets: HoldTargetInput[] = from
    ? [{ kind: from.kind, value: from.value }]
    : [
        ...[...picked].sort().map((value) => ({ kind: "source" as const, value })),
        ...[...pickedRepos].sort().map((id) => ({ kind: "repository" as const, value: `repo:${id}` })),
        ...addresses
          .split("\n")
          .map((a) => a.trim())
          .filter(Boolean)
          .map((value) => ({ kind: "document" as const, value })),
      ];
  // The hold the targets join, or none for a new hold.
  const joins = addTo?.hold_id ?? (choice === "new" ? null : choice);
  const ready = (joins !== null || reason.trim() !== "") && targets.length > 0;
  const changed = () => {
    setCoverage(null);
    setLine(null);
  };

  const run = async (dryRun: boolean) => {
    if (inFlight.current || !ready) return;
    inFlight.current = true;
    setBusy(true);
    setLine(null);
    try {
      const r =
        joins === null
          ? await placeLegalHold(scope, { reason: reason.trim(), targets, dry_run: dryRun })
          : await updateLegalHold(scope, { hold_id: joins, add_targets: targets, dry_run: dryRun });
      if (!mounted.current) return;
      if (dryRun) setCoverage(r.hold);
      else onPlaced(r.hold);
    } catch (err) {
      if (!mounted.current) return;
      const copy = placeErrorCopy(err);
      if (copy.blocks) setBlocked(copy.text);
      else setLine(copy.text);
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void run(coverage === null);
  };
  const title = from
    ? `Place a legal hold on '${from.title || from.value}'?`
    : addTo
      ? `Add targets to ${addTo.hold_id}`
      : "New legal hold";
  const matter = (
    <>
      <TextField
        id={`${id}reason`}
        label="Matter or reason"
        placeholder="Matter 2026-14"
        value={reason}
        onChange={(v) => {
          setReason(v);
          changed();
        }}
        readOnly={busy}
        maxLength={REASON_MAX}
      />
      <p className="-mt-3 text-xs text-text-muted">Shown to namespace admins only.</p>
    </>
  );

  return (
    <Modal open onOpenChange={(open) => !open && !busy && onClose()} title={title} className="w-full max-w-[560px]">
      <form noValidate className="space-y-4" onSubmit={submit}>
        {from ? (
          <>
            {holds === null ? (
              <p className="text-sm text-text-muted">Loading legal holds…</p>
            ) : (
              holds.length > 0 && (
                <ChoiceGroup
                  label="Legal hold"
                  value={choice}
                  disabled={busy}
                  onChange={(v) => {
                    setChoice(v);
                    changed();
                  }}
                  options={[
                    { value: "new", label: "New legal hold" },
                    ...holds.map((h) => ({ value: h.hold_id, label: `Add to ${h.hold_id} · ${h.reason}` })),
                  ]}
                />
              )
            )}
            {choice === "new" && matter}
          </>
        ) : (
          <>
            {!addTo && matter}
            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm font-medium">Sources</legend>
              {sources === null ? (
                <p className="text-sm text-text-muted">Loading sources…</p>
              ) : sources.length === 0 ? (
                <p className="text-sm text-text-muted">This namespace has no source.</p>
              ) : (
                sources.map((s) => (
                  <div key={s.name}>
                    <Checkbox
                      label={sourceLabel(s)}
                      checked={picked.has(s.name)}
                      disabled={!holdable(s) || busy}
                      onCheckedChange={(on) => {
                        const next = new Set(picked);
                        if (on === true) next.add(s.name);
                        else next.delete(s.name);
                        setPicked(next);
                        changed();
                      }}
                    />
                  </div>
                ))
              )}
            </fieldset>
            {repositories.length > 0 && (
              <fieldset className="space-y-2">
                <legend className="mb-1 text-sm font-medium">Repository documents</legend>
                {repositories.map((r) => (
                  <div key={r.id}>
                    <Checkbox
                      label={`${r.name} (${r.documents.toLocaleString()} document${r.documents === 1 ? "" : "s"})`}
                      checked={pickedRepos.has(r.id)}
                      disabled={busy}
                      onCheckedChange={(on) => {
                        const next = new Set(pickedRepos);
                        if (on === true) next.add(r.id);
                        else next.delete(r.id);
                        setPickedRepos(next);
                        changed();
                      }}
                    />
                  </div>
                ))}
              </fieldset>
            )}
            <TextAreaField
              id={`${id}documents`}
              label="Documents, one address per line"
              placeholder="docs://contracts/acme-msa.pdf"
              value={addresses}
              onChange={(v) => {
                setAddresses(v);
                changed();
              }}
              readOnly={busy}
              rows={3}
            />
          </>
        )}
        <p className="text-sm text-text-muted">{PLACE_BODY}</p>
        {coverage && (
          <p className="text-sm">
            {coverageLine(coverage, Object.fromEntries(repositories.map((r) => [r.id, r.name])))}
          </p>
        )}
        {coverage && conflictsLine(coverage) && <Alert role="status" state="warning" text={conflictsLine(coverage)} />}
        {line && <Alert role="alert" state="danger" text={line} />}
        {blocked && <Alert role="status" state="warning" text={blocked} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          {coverage === null ? (
            <BusyButton type="secondary" htmlType="submit" busy={busy} disabled={!ready}>
              Check coverage
            </BusyButton>
          ) : (
            !blocked && (
              <BusyButton type="primary" htmlType="submit" busy={busy} disabled={!ready}>
                {joins === null ? "Place" : "Add to hold"}
              </BusyButton>
            )
          )}
        </ModalFooter>
      </form>
    </Modal>
  );
}
