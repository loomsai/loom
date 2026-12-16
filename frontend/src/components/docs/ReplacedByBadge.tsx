import { Link } from "@clickhouse/click-ui/Link";
import type { OpenDocument, ReplacedByOut } from "../../api/knowledge";
import { docsText, linkedName } from "../../lib/docsText";

/** "Replaced by <title>", which opens the replacing document; for a caller who cannot read
 *  it, "Replaced by a document you can't read", naming nothing. */
export function ReplacedByBadge({
  replacedBy,
  pageNs,
  onOpen,
  className = "",
}: {
  replacedBy: ReplacedByOut | null | undefined;
  pageNs: string;
  onOpen: OpenDocument;
  className?: string;
}) {
  if (!replacedBy) return null;
  const uri = replacedBy.readable ? replacedBy.source_uri : "";
  if (!uri)
    return (
      <span className={`text-xs text-text-muted ${className}`}>{docsText("ui.links.replaced_by_unreadable")}</span>
    );
  return (
    <Link
      component="button"
      type="button"
      size="sm"
      className={className}
      onClick={() => onOpen(uri, replacedBy.namespace || pageNs)}
    >
      {docsText("ui.links.replaced_by", { title: linkedName(replacedBy, pageNs) })}
    </Link>
  );
}
