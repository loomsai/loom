import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type KnowledgeEntry, type ReplacesOut, listKnowledge, updateKnowledgeMetadata } from "../api";
import { IconButton } from "../components/IconButton";
import { toast } from "../components/Toast";
import { WriteConflictNotice } from "../components/WriteConflictNotice";
import { Alert, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { docsText, linkedName } from "../lib/docsText";
import { errorLine } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { type WriteConflict, conflictOf, overRevision } from "../lib/guardedWrite";
import { useAbortableEffect } from "../lib/hooks";
import { notApplied } from "../lib/notApplied";

/** How many documents one document replaces (`knowledge.update_metadata`'s `replaces`). */
const REPLACES_MAX = 10;
// How many documents of the namespace the address field suggests, and after how long a pause.
const SUGGESTED = 8;
const SUGGEST_AFTER_MS = 250;

/** A replaced document as `replaces` names it: its address in the page's namespace, else
 *  `knowledge:<namespace>/<address>`. */
const addressOf = (r: ReplacesOut, pageNs: string) =>
  !r.namespace || r.namespace === pageNs ? (r.source_uri ?? "") : `knowledge:${r.namespace}/${r.source_uri}`;

/** A replaced document the person reads that is no longer live: a rename deleted it. */
const deleted = (r: ReplacesOut) => r.readable && !r.live;

export interface ReplacesDialogProps {
  onOpenChange: (open: boolean) => void;
  place: { org: string; namespace: string };
  sourceUri: string;
  /** The revision the document view read: the save is guarded by it. */
  revision: number;
  /** `knowledge.get`'s `replaces`. */
  replaces: readonly ReplacesOut[];
  onSaved: () => void;
  /** A conflict's Reload: the view shows the document as it is now. */
  onReload: () => void;
}

/**
 * Replaces…: the documents this one replaces. Those its frontmatter declares are listed
 * read-only; the list set here is edited, by a document of this namespace picked by its
 * address or by any address typed, and saved over the revision read. A document the person
 * cannot read is named nowhere, and a list holding one is shown read-only and not saved:
 * sending the list without it would drop it.
 */
export function ReplacesDialog({
  onOpenChange,
  place,
  sourceUri,
  revision,
  replaces,
  onSaved,
  onReload,
}: ReplacesDialogProps) {
  const fromField = replaces.filter((r) => r.declared_by === "field");
  const locked = fromField.some((r) => !r.readable);
  const [list, setList] = useState(() => fromField.filter((r) => r.readable).map((r) => addressOf(r, place.namespace)));
  const deletedAddresses = new Set(fromField.filter(deleted).map((r) => addressOf(r, place.namespace)));
  const [typed, setTyped] = useState("");
  const [suggested, setSuggested] = useState<KnowledgeEntry[]>([]);
  const [invalid, setInvalid] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState<WriteConflict | null>(null);
  const [busy, setBusy] = useState(false);
  const full = list.length >= REPLACES_MAX;
  const prefix = typed.trim();

  // The documents of this namespace whose address starts with what is typed, once typing pauses.
  useAbortableEffect(
    async (signal, live) => {
      setSuggested([]);
      if (!prefix || prefix.startsWith("knowledge:")) return;
      await new Promise((settle) => setTimeout(settle, SUGGEST_AFTER_MS));
      if (!live()) return;
      const r = await listKnowledge(place, {
        uriPrefix: [prefix],
        fields: ["source_uri", "title"],
        limit: SUGGESTED,
        signal,
      });
      if (live()) setSuggested(r.rows.filter((d) => d.source_uri !== sourceUri));
    },
    [place.org, place.namespace, prefix],
  );

  const add = (address: string) => {
    if (!address || full || list.includes(address)) return;
    setList([...list, address]);
    setTyped("");
    setInvalid(null);
  };
  const remove = (i: number) => {
    setList(list.filter((_, at) => at !== i));
    setInvalid(null);
  };

  const save = async () => {
    setBusy(true);
    setError("");
    setInvalid(null);
    setConflict(null);
    try {
      const answer = await updateKnowledgeMetadata(place, sourceUri, { replaces: list, ...overRevision(revision) });
      const conflicted = conflictOf(sourceUri, answer);
      if (conflicted) return setConflict(conflicted);
      if (notApplied(answer, ["replaces"]).length)
        return setError(docsText("ui.not_supported_write", { field: "replaces" }));
      toast(docsText("ui.links.replaces_saved"), "ok");
      onOpenChange(false);
      onSaved();
    } catch (e) {
      // The entry the refusal names is marked where it is listed.
      const at = e instanceof ApiError && e.detail.reason === "replaces_unknown" ? e.detail.index : null;
      if (typeof at === "number") setInvalid(at);
      else setError(errorLine(e));
    } finally {
      setBusy(false);
    }
  };

  // Listed, not edited: what the frontmatter declares, and what the person cannot read.
  const fixed = replaces.filter((r) => r.declared_by === "frontmatter" || !r.readable);
  const offered = suggested.filter((d) => !list.includes(d.source_uri));
  return (
    <Modal
      open
      onOpenChange={(v) => !busy && onOpenChange(v)}
      title={docsText("ui.links.replaces_title")}
      description={docsText("ui.links.replaces_text")}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-3 text-sm">
        <ul className="m-0 list-none space-y-1 p-0 text-xs">
          {fixed.map((r, i) => (
            <li key={`fixed:${i}`}>
              <span className="text-text">
                {r.readable ? linkedName(r, place.namespace) : docsText("ui.links.replaces_unreadable")}
              </span>
              <span className="text-text-muted">
                {r.declared_by === "frontmatter" && ` · ${docsText("ui.links.replaces_frontmatter")}`}
                {deleted(r) && ` · ${docsText("ui.links.replaces_deleted")}`}
              </span>
            </li>
          ))}
          {list.map((address, i) => (
            <li key={address} className="flex flex-wrap items-center gap-2">
              <span>
                <code className="text-text">{address}</code>
                {deletedAddresses.has(address) && (
                  <span className="text-text-muted">{` · ${docsText("ui.links.replaces_deleted")}`}</span>
                )}
              </span>
              {!locked && (
                <IconButton
                  icon="cross"
                  size="xs"
                  minTarget
                  label={docsText("ui.links.replaces_remove", { name: address })}
                  onClick={() => remove(i)}
                  disabled={busy}
                />
              )}
              {invalid === i && (
                <span role="alert" className="basis-full text-danger">
                  {docsText("ui.links.replaces_unknown")}
                </span>
              )}
            </li>
          ))}
        </ul>
        {locked ? (
          <p className="m-0 text-xs text-text-muted">{docsText("ui.links.replaces_locked")}</p>
        ) : (
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              add(prefix);
            }}
          >
            <div className="min-w-0 flex-1">
              <TextField
                id="replaces-address"
                label={docsText("ui.links.replaces_address")}
                value={typed}
                onChange={setTyped}
                aria-describedby="replaces-address-hint"
                disabled={full || busy}
              />
            </div>
            <Button type="secondary" htmlType="submit" disabled={!prefix || full || busy}>
              {docsText("ui.links.replaces_add")}
            </Button>
            <p id="replaces-address-hint" className="m-0 basis-full text-xs text-text-muted">
              {docsText("ui.links.replaces_hint")}
            </p>
          </form>
        )}
        {offered.length > 0 && !full && (
          <ul className="m-0 list-none space-y-1 p-0 text-xs">
            {offered.map((d) => (
              <li key={d.source_uri}>
                <Button type="empty" htmlType="button" onClick={() => add(d.source_uri)}>
                  {d.title ? `${d.title} · ${d.source_uri}` : d.source_uri}
                </Button>
              </li>
            ))}
          </ul>
        )}
        {full && (
          <p className="m-0 text-xs text-text-muted">
            {docsText("ui.links.replaces_max", { n: String(REPLACES_MAX) })}
          </p>
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
        {conflict && <WriteConflictNotice act="edit" conflict={conflict} onReload={onReload} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onOpenChange(false)}>
          {docsText("ui.dialog.cancel")}
        </Button>
        <Unavailable reason={locked ? docsText("ui.links.replaces_locked") : null}>
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={save}>
            {docsText("ui.links.save")}
          </BusyButton>
        </Unavailable>
      </ModalFooter>
    </Modal>
  );
}
