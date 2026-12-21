/**
 * A Slack follow item's channel-name patterns: an Include and an Exclude list, one pattern
 * a line. The form that holds them names, with its other problems, each line the server
 * would refuse (followPatternProblems), before anything is sent.
 */
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { MAX_FOLLOW_GLOBS } from "../lib/knowledgeSources";

/** Under the lists: how a pattern matches. */
export const FOLLOW_PATTERNS_HELP = `One channel-name pattern a line, up to ${MAX_FOLLOW_GLOBS} in each list: * matches any run of characters, ? one. A channel is followed when an Include pattern matches its name (any name while Include is empty) and no Exclude pattern does.`;

export function FollowPatterns({
  idPrefix,
  include,
  exclude,
  onInclude,
  onExclude,
}: {
  /** Prefixes the fields' ids, so two forms on a page keep theirs apart. */
  idPrefix: string;
  include: string;
  exclude: string;
  onInclude: (text: string) => void;
  onExclude: (text: string) => void;
}) {
  const helpId = `${idPrefix}-follow-help`;
  return (
    <div className="space-y-2">
      <div className="grid gap-2 sm:grid-cols-2">
        <TextAreaField
          id={`${idPrefix}-follow-include`}
          label="Include"
          rows={3}
          className="font-mono"
          placeholder="eng-*"
          value={include}
          onChange={onInclude}
          aria-describedby={helpId}
        />
        <TextAreaField
          id={`${idPrefix}-follow-exclude`}
          label="Exclude"
          rows={3}
          className="font-mono"
          placeholder="eng-social"
          value={exclude}
          onChange={onExclude}
          aria-describedby={helpId}
        />
      </div>
      <p id={helpId} className="text-xs text-text-muted">
        {FOLLOW_PATTERNS_HELP}
      </p>
    </div>
  );
}
