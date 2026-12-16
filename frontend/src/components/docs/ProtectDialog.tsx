/** Protect: a selection of documents (one `knowledge.update_metadata {protected: true}` per
 *  document), or every document of a collection, now and later (its prefix ""). The
 *  confirmation says what it covers and what it does not. */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { CollectionEntry, KnowledgeEntry } from "../../api";
import {
  prefixesWith,
  setCollectionDocumentRules,
  setDocumentProtection,
  storedDocumentRules,
} from "../../api/documentRules";
import { collectionTitle } from "../../lib/collections";
import { docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { asSentence, humanizeError } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { Modal, ModalFooter } from "../ui/Modal";
import { toast } from "../Toast";
import { isRepositoryDocument } from "./LockBadge";

export type ProtectTarget =
  | { kind: "documents"; rows: KnowledgeEntry[]; fallbackNamespace: string }
  | { kind: "collection"; collection: CollectionEntry; children: CollectionEntry[] };

function words(e: unknown): string {
  return e instanceof ApiError && e.serverMessage ? asSentence(e.serverMessage) : humanizeError(e);
}

export function ProtectDialog({
  org,
  target,
  onClose,
  onDone,
}: {
  org: string;
  target: ProtectTarget;
  onClose: () => void;
  /** After the writes: the documents now protected, by (namespace, source_uri). */
  onDone?: (protectedDocs: { namespace: string; source_uri: string }[]) => void;
}) {
  const mounted = useMounted();
  const [busy, setBusy] = useState(false);
  const [failures, setFailures] = useState<string[]>([]);
  const docs = target.kind === "documents" ? target.rows : [];
  const repoDocs = docs.filter(isRepositoryDocument);
  const toProtect = docs.filter((r) => !isRepositoryDocument(r) && !r.protected_by);
  const named = target.kind === "collection" ? collectionTitle(target.collection) : "";
  const title =
    target.kind === "collection"
      ? docsText("ui.review.protect_collection_title", { collection: named })
      : docsCount("ui.review.protect_title", toProtect.length);
  const skipped = docs.length - repoDocs.length - toProtect.length;

  const confirm = async () => {
    setBusy(true);
    setFailures([]);
    if (target.kind === "collection") {
      const { namespace } = target.collection;
      try {
        const prefixes = prefixesWith(await storedDocumentRules(org, namespace), [""]);
        if (prefixes) await setCollectionDocumentRules(org, namespace, { protected_prefixes: prefixes });
        toast(docsText("ui.review.protected_collection", { collection: named }), "ok");
        onDone?.([]);
        onClose();
      } catch (e) {
        if (mounted.current) setFailures([words(e)]);
      } finally {
        if (mounted.current) setBusy(false);
      }
      return;
    }
    const done: { namespace: string; source_uri: string }[] = [];
    const failed: string[] = [];
    for (const r of toProtect) {
      const namespace = r.namespace || target.fallbackNamespace;
      try {
        await setDocumentProtection({ org, namespace }, r.source_uri, true);
        done.push({ namespace, source_uri: r.source_uri });
      } catch (e) {
        failed.push(docsText("ui.review.failed", { name: r.title || r.source_uri, reason: words(e) }));
      }
    }
    onDone?.(done);
    if (!mounted.current) return;
    setBusy(false);
    if (done.length) toast(docsCount("ui.review.protected_done", done.length), "ok");
    if (failed.length) setFailures(failed);
    else onClose();
  };

  return (
    <Modal open onOpenChange={(open) => !open && !busy && onClose()} title={title} className="w-full max-w-[520px]">
      <div className="space-y-3 text-sm">
        {target.kind === "collection" ? (
          <>
            <p className="m-0">{docsText("ui.review.protect_collection_text", { collection: named })}</p>
            {target.children.length > 0 && (
              <p className="m-0 text-text-muted">
                {docsText("ui.review.protect_not_covered", {
                  collections: target.children.map(collectionTitle).join(", "),
                })}
              </p>
            )}
          </>
        ) : (
          <>
            <p className="m-0">{docsText("ui.review.protect_text")}</p>
            {repoDocs.length > 0 && (
              <p className="m-0 text-text-muted">{docsCount("ui.review.protect_repo_skipped", repoDocs.length)}</p>
            )}
            {skipped > 0 && (
              <p className="m-0 text-text-muted">{docsText("ui.review.protect_already", { n: String(skipped) })}</p>
            )}
          </>
        )}
        {failures.length > 0 && (
          <ul role="alert" className="m-0 list-none space-y-0.5 p-0 text-xs text-danger">
            {failures.map((f) => (
              <li key={f}>{f}</li>
            ))}
          </ul>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          {docsText(failures.length ? "ui.dialog.close" : "ui.dialog.cancel")}
        </Button>
        <Button
          type="primary"
          htmlType="button"
          onClick={() => void confirm()}
          loading={busy}
          disabled={busy || (target.kind === "documents" && toProtect.length === 0)}
        >
          {docsText("ui.review.protect")}
        </Button>
      </ModalFooter>
    </Modal>
  );
}
