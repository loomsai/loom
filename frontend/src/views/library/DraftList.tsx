/** A document's drafts in its preview, for a writer of its namespace: every author's drafts
 *  of the last 30 days, open first, each opening its review (an outdated or decided one
 *  read only). */
import { Button } from "@clickhouse/click-ui/Button";
import { ageSince, authorLabel, type Draft } from "../../api/documentDrafts";
import { docsText, type DocsTextKey } from "../../lib/docsText";

const STATE_WORDS: Record<Draft["state"], DocsTextKey> = {
  open: "ui.review.state.open",
  outdated: "ui.review.state.outdated",
  published: "ui.review.state.published",
  rejected: "ui.review.state.rejected",
};

export function DraftList({ drafts, onOpen }: { drafts: Draft[]; onOpen: (draftId: string) => void }) {
  if (drafts.length === 0) return null;
  return (
    <section className="px-1 pb-4">
      <h3 className="m-0 mb-1 text-xs font-semibold text-text-muted">{docsText("ui.review.drafts_title")}</h3>
      <ul className="m-0 flex list-none flex-col gap-1 p-0 text-sm">
        {drafts.map((d) => {
          // A code draft names Loom, which wrote it, and the person who asked for it.
          const code = d.drafted_from === "code";
          const named = { author: authorLabel(d.author, code ? "" : d.author_kind), age: ageSince(d.created_at) };
          const row = code ? "ui.review.drafts_row_code" : "ui.review.drafts_row";
          return (
            <li key={d.draft_id} className="flex flex-wrap items-center gap-2">
              <span>{docsText(row, { ...named, state: docsText(STATE_WORDS[d.state]) })}</span>
              <Button
                type="secondary"
                htmlType="button"
                // Each row's button is named by its draft, not one "Review" among several.
                aria-label={docsText(code ? "ui.review.open_label_code" : "ui.review.open_label", named)}
                onClick={() => onOpen(d.draft_id)}
              >
                {docsText("ui.review.open")}
              </Button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
