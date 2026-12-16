// What `skill.usage` says needs attention on a skill, as labels. The codes are the
// server's; the page keeps a short label and the one-line meaning of each.
import { Badge } from "@clickhouse/click-ui/Badge";
import { sentenceCase } from "../../lib/format";

/** The label of each stale code and what it means, in the server's own sentence for it. */
const STALE: Record<string, { label: string; means: string }> = {
  draft_waiting: { label: "Long wait for review", means: "A draft has waited for review for more than 14 days." },
  draft_evidence_gone: {
    label: "Draft evidence gone",
    means:
      "A draft names evidence that no longer exists, so it cannot be published. Save it again without that evidence.",
  },
  unknown_operation: {
    label: "Names an unknown operation",
    means: "The published revision names an operation this server does not serve.",
  },
  fork_original_changed: {
    label: "Original changed",
    means:
      "The skill this one was forked from now serves another revision. Fork it again to take the new text, or keep this skill as the namespace's own.",
  },
  fork_original_gone: {
    label: "Original gone",
    means: "The skill this one was forked from is no longer published. This skill stays as the namespace's own.",
  },
};

/** The label of a stale code; a code a later build answers shows by its name, in words. */
export function staleLabel(code: string): { label: string; means?: string } {
  return STALE[code] ?? { label: sentenceCase(code.replaceAll("_", " ")) };
}

/** One label a code. */
export function StaleBadges({ codes }: { codes: string[] }) {
  return (
    <>
      {codes.map((code) => (
        <Badge key={code} text={staleLabel(code).label} state="warning" size="sm" />
      ))}
    </>
  );
}

/** What each code means, one line a code that this build has words for. */
export function StaleMeanings({ codes, className = "" }: { codes: string[]; className?: string }) {
  const known = codes.map(staleLabel).filter((s) => s.means);
  if (known.length === 0) return null;
  return (
    <div className={`text-xs text-text-muted ${className}`}>
      {known.map((s) => (
        <p key={s.label} className="m-0">
          {s.label}: {s.means}
        </p>
      ))}
    </div>
  );
}
