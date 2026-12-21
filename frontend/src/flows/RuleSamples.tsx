import { listTimeTitle } from "../lib/format";
import type { RuleSample } from "../lib/knowledgeSources";

/** The stored items an exclusion rule's dry run matched: each title, then its topic or
 *  first line, its time and what matched. The Exclusion rules section and Exclude from its
 *  source…'s series choice draw them alike. */
export function RuleSamples({ samples }: { samples: readonly RuleSample[] }) {
  return (
    <ul className="max-h-48 overflow-y-auto divide-y divide-border text-xs">
      {samples.map((s, i) => (
        <li key={`${s.title}:${i}`} className="py-1">
          <span className="block break-words">{s.title}</span>
          <span className="block text-text-muted break-words">
            {[
              s.first_line && s.first_line !== s.title ? s.first_line : "",
              listTimeTitle(s.item_time),
              `${s.matched_field}: ${s.matched_text}`,
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </li>
      ))}
    </ul>
  );
}
