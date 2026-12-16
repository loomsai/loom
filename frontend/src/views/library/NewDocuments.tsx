/** The Has draft filter's new documents: addresses no document holds yet whose first draft
 *  waits for review, which no document row lists. Each draft's button opens its review. */
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { ageLabel, authorLabel, type DocumentWithDrafts } from "../../api/documentDrafts";
import { NewDocumentBadge } from "../../components/docs/NewDocumentBadge";
import { docsText } from "../../lib/docsText";

export function NewDocuments({
  docs,
  onOpen,
}: {
  docs: DocumentWithDrafts[];
  onOpen: (doc: DocumentWithDrafts, draftId: string) => void;
}) {
  if (docs.length === 0) return null;
  return (
    <ul className="m-0 mb-2 flex list-none flex-col gap-2 p-0">
      {docs.map((doc) => (
        <li key={`${doc.namespace}\n${doc.source_uri}`} className="rounded-lg border border-border px-3 py-2">
          <span className="flex min-w-0 flex-wrap items-center gap-2">
            <Icon name="document" size="sm" aria-hidden="true" className="shrink-0" />
            <span className="min-w-0 truncate text-sm font-semibold">{doc.title || doc.source_uri}</span>
            <NewDocumentBadge />
          </span>
          {doc.title && <code className="block text-xs text-text-muted break-all">{doc.source_uri}</code>}
          <ul className="m-0 mt-1 flex list-none flex-col gap-1 p-0 text-sm">
            {doc.open_drafts.map((d) => {
              // A code draft names Loom, which wrote it, and the person who asked for it.
              const code = d.drafted_from === "code";
              const named = { author: authorLabel(d.author, code ? "" : d.author_kind), age: ageLabel(d.age_s) };
              return (
                <li key={d.draft_id} className="flex flex-wrap items-center gap-2">
                  <span>
                    {docsText(code ? "ui.review.drafts_row_code" : "ui.review.drafts_row", {
                      ...named,
                      state: docsText("ui.review.state.open"),
                    })}
                  </span>
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={docsText(code ? "ui.review.open_label_code" : "ui.review.open_label", named)}
                    onClick={() => onOpen(doc, d.draft_id)}
                  >
                    {docsText("ui.review.open")}
                  </Button>
                </li>
              );
            })}
          </ul>
        </li>
      ))}
    </ul>
  );
}
