/**
 * The pieces both add dialogs show for a file: what the deployment will read it as
 * (`knowledge.formats`), and where its ingest job is. The browser parses nothing:
 * the server's extractor does, and the document shows its text once it publishes.
 */
import { useEffect, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import { type Identity, type KnowledgeFormats, knowledgeFormats } from "../api";
import { formatBytesShort } from "../lib/format";
import type { FileVerdict } from "../lib/fileIngest";

/** The deployment's formats, read when `open` turns true; null until read, or from a
 *  server that predates `knowledge.formats`. */
export function useKnowledgeFormats(id: Pick<Identity, "org" | "namespace">, open: boolean): KnowledgeFormats | null {
  return useKnowledgeFormatsRead(id, open).formats;
}

/** The deployment's formats and whether the read has answered: `settled` false while it
 *  is on its way, true once it answered, with `formats` null when it could not be read. */
export function useKnowledgeFormatsRead(
  id: Pick<Identity, "org" | "namespace">,
  open: boolean,
): { formats: KnowledgeFormats | null; settled: boolean } {
  const [read, setRead] = useState<{ formats: KnowledgeFormats | null; settled: boolean }>({
    formats: null,
    settled: false,
  });
  const { org, namespace } = id;
  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    knowledgeFormats({ org, namespace }, { signal: ctrl.signal })
      .then((formats) => setRead({ formats, settled: true }))
      // Unread: the one-file dialog still sends the file and reports the job.
      .catch(() => {
        if (!ctrl.signal.aborted) setRead({ formats: null, settled: true });
      });
    return () => ctrl.abort();
  }, [open, org, namespace]);
  return read;
}

/** The formats a person can pick, in words: "markdown, pdf, …" (the available ones), with the
 *  extensions of one whose name is none of them ("transcript (.vtt, .transcript.json)"). */
export function readableFormats(formats: KnowledgeFormats | null): string {
  if (!formats) return "";
  return formats.formats
    .filter((f) => f.available)
    .map((f) =>
      f.extensions.length && !f.extensions.includes(f.format)
        ? `${f.format} (${f.extensions.map((e) => `.${e}`).join(", ")})`
        : f.format,
    )
    .join(", ");
}

/** A picked file: its name, size and the format it is read as, with whether this
 *  deployment reads it. */
export function PickedFile({ file, verdict }: { file: File; verdict: FileVerdict }) {
  return (
    <div className="flex flex-wrap items-center justify-center gap-2">
      <Icon name="document" size="sm" aria-hidden="true" />
      <span className="font-medium break-all">{file.name}</span>
      <span className="text-text-muted">· {formatBytesShort(file.size)}</span>
      {verdict.format && (
        <Badge
          size="sm"
          state={verdict.available === false ? "danger" : verdict.available ? "success" : "neutral"}
          text={
            verdict.available === false
              ? `${verdict.format}: not read here`
              : verdict.available === null
                ? `${verdict.format}: can't check now`
                : verdict.format
          }
        />
      )}
    </div>
  );
}

/** "Publish what could be read" for a file part of which may not extract. */
export function AllowPartial({
  checked,
  onChange,
  disabled = false,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <Checkbox
      label="Publish what could be read if part of the file cannot be (marked partial)"
      checked={checked}
      disabled={disabled}
      onCheckedChange={(c) => onChange(c === true)}
    />
  );
}

/** Where the upload and its job are: one line, read out as it changes. */
export function IngestProgress({ step }: { step: string }) {
  if (!step) return null;
  return (
    <p role="status" aria-live="polite" className="text-sm text-text-muted">
      {step}
    </p>
  );
}
