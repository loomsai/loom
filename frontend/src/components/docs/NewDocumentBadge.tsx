/** The mark of an address no document holds yet whose first draft waits for review: a
 *  badge, worded again for a screen reader as part of the row's name. */
import { Badge } from "@clickhouse/click-ui/Badge";
import { docsText } from "../../lib/docsText";

export function NewDocumentBadge() {
  return (
    <span className="inline-flex shrink-0">
      <Badge text={docsText("ui.review.new_document")} state="warning" size="sm" aria-hidden="true" />
      <span className="sr-only">{docsText("ui.review.new_document_sr")}</span>
    </span>
  );
}
