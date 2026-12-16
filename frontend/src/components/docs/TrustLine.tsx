import { Badge } from "@clickhouse/click-ui/Badge";
import type { TrustPart } from "../../lib/trust";

/** A document's trust word (`lib/trust.ts`): one badge per word, worst first; nothing for a
 *  document with no word, so nothing reads as checked and passed. */
export function TrustLine({ parts, className = "" }: { parts: readonly TrustPart[]; className?: string }) {
  if (parts.length === 0) return null;
  return (
    <span className={`inline-flex flex-wrap items-center gap-1 ${className}`}>
      {parts.map((p) => (
        <Badge key={p.text} text={p.text} state={p.tone} size="sm" />
      ))}
    </span>
  );
}
