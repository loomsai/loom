import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { updateKnowledgeMetadata, type Identity, type KnowledgeEntry } from "../api";
import { toast } from "../components/Toast";
import { WriteConflictNotice } from "../components/WriteConflictNotice";
import { Alert } from "../components/ui/Alert";
import { committedAnyway, humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { type WriteConflict, conflictOf, overRevision, useOpenedRevision } from "../lib/guardedWrite";
import { holdErrorCopy, openHoldAction } from "../lib/legalHolds";
import { Modal, ModalFooter } from "../components/ui/Modal";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  identity: Pick<Identity, "org" | "namespace">;
  entry: KnowledgeEntry | null;
  onSaved: () => void;
  /** A conflict's Reload: the page shows the document as it is now (`live` false: none is
   *  live). */
  onReload: (live: boolean) => void;
}

/**
 * Edit title + description + tags without re-uploading the file.
 *
 * Source URI is read-only by design — it's the stable identifier
 * the agent cites, and renaming it would silently break every
 * external reference. To use a different URI, delete + re-add.
 *
 * Without `reindex` it doesn't rewrite chunks: each chunk's stored context
 * (embedded and lexically scored) keeps the OLD title + description. The
 * doc row updates immediately; chunks stay as-is until a reindex or a full
 * content re-upload. Note surfaced inline so the user understands.
 *
 * The edit is guarded by the revision read as the dialog opens, which must be the one whose
 * text, title and tags the list row showed: one written since stores nothing, and the dialog
 * keeps what was typed beside what is live now.
 */
export function EditDocumentMetadataDialog({ open, onOpenChange, identity, entry, onSaved, onReload }: Props) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [tagsInput, setTagsInput] = useState("");
  const [reindex, setReindex] = useState(false);
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState<WriteConflict | null>(null);
  const opened = useOpenedRevision(identity, open ? entry : null);
  const shownConflict = conflict ?? opened.conflict;

  useEffect(() => {
    if (open && entry) {
      setTitle(entry.title || "");
      setDescription(entry.description || "");
      setTagsInput((entry.tags || []).join(", "));
      setReindex(false);
      setConflict(null);
    }
  }, [open, entry]);

  if (!entry) return null;

  const onSave = async () => {
    if (opened.revision === null) return;
    setBusy(true);
    setConflict(null);
    try {
      const tags = tagsInput
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean);
      const r = await updateKnowledgeMetadata(identity, entry.source_uri, {
        title: title.trim(),
        description: description.trim(),
        tags,
        reindex,
        ...overRevision(opened.revision),
      });
      const conflicted = conflictOf(entry.source_uri, r);
      if (conflicted) {
        setConflict(conflicted);
        return;
      }
      if (reindex && r.chunks_reindexed > 0) {
        toast(`Saved · re-embedded ${r.chunks_reindexed} chunks`, "ok");
      } else {
        toast("Saved", "ok");
      }
      onSaved();
      onOpenChange(false);
    } catch (e) {
      // Deleted since the dialog opened: there is nothing to save over.
      if (e instanceof ApiError && e.code === "NOT_FOUND") {
        setConflict({ sourceUri: entry.source_uri, current: null, note: "" });
        return;
      }
      // Tags that drop a held document's source tag, or holds that could not be read:
      // nothing was saved, and the dialog keeps the edit.
      const held = holdErrorCopy(e, "edit");
      if (held) {
        toast(held.text, "error", { action: openHoldAction(held, identity.namespace) });
        return;
      }
      if (committedAnyway("Save failed", e)) {
        onSaved();
        onOpenChange(false);
      }
    } finally {
      setBusy(false);
    }
  };

  const close = (v: boolean) => {
    if (!busy) onOpenChange(v);
  };

  return (
    <Modal open={open} onOpenChange={close} title="Edit details" className="w-full max-w-[540px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSave();
        }}
      >
        <div className="space-y-4">
          <TextField
            id="edit-doc-source-uri"
            label="Source URI (read-only — stable identifier the agent cites)"
            value={entry.source_uri}
            onChange={() => undefined}
            readOnly
          />
          <TextField
            id="edit-doc-title"
            label="Title"
            value={title}
            onChange={setTitle}
            placeholder={entry.original_filename || "Onboarding guide"}
          />
          <TextAreaField
            id="edit-doc-description"
            label="Description"
            value={description}
            onChange={setDescription}
            placeholder="What's in this document, in one or two sentences."
            rows={3}
          />
          <TextField
            id="edit-doc-tags"
            label="Tags (comma-separated)"
            value={tagsInput}
            onChange={setTagsInput}
            placeholder="reference, work"
          />
          <div>
            <Checkbox
              label="Re-embed chunks with the new metadata"
              aria-describedby="edit-doc-reindex-hint"
              checked={reindex}
              onCheckedChange={(x) => setReindex(x === true)}
            />
            <p id="edit-doc-reindex-hint" className="mt-1 text-xs text-text-muted">
              Rewrites each chunk with the new title + description for both search legs, without re-uploading. Re-embeds
              every chunk of the document on each save.
            </p>
          </div>
          {!!opened.error && <Alert role="alert" state="danger" text={humanizeError(opened.error, { read: true })} />}
          {shownConflict && (
            <WriteConflictNotice
              act="edit"
              conflict={shownConflict}
              atOpen={!conflict}
              onReload={() => onReload(!!shownConflict.current)}
            />
          )}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={() => close(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy} disabled={busy || opened.revision === null}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
