import type { MemoryStage } from "../../api";
import { PROPOSED_TAG, tagLabel, UNDECIDED_TIP, USER_TAG } from "../../lib/format";
import { Chip } from "./Chip";

export interface TagListProps {
  tags: string[];
  /** Pressing a tag filters the list by it, or takes the filter off again. */
  onTagClick?: (tag: string) => void;
  /** Tags the list is filtered by, lowercased: their chips read as pressed. */
  activeTags?: ReadonlySet<string>;
  /** The row's stage from the server; undefined from a server a release behind. */
  stage?: MemoryStage;
  /** Pressing the "undecided" chip of an undecided row (the list's Undecided status). */
  onStageClick?: () => void;
  /** The list shows undecided rows only: the "undecided" chip reads as pressed. */
  stageActive?: boolean;
  /** Chips shown before the rest of the tags fold into "+N". */
  max?: number;
  className?: string;
}

/**
 * A row's tags: outlined chips (an agent is a filled badge, so outline against fill tells
 * the two apart without a `#`), at most three, then "+N" with the rest in its tooltip. A
 * tag the list is filtered by reads as pressed, the fill Click UI gives a checked control.
 *
 * An undecided row's "undecided" chip comes first and stands for its `decision:proposed`
 * tag. The tags printed in words come next, so "+N" never hides them.
 *
 * Pressable tags stay on one line under a coarse pointer: each one's 44 px hit area reaches
 * past its 24 px box, so a second line would overlap the first. A tag truncates instead,
 * and "+N" keeps its width.
 */
export function TagList({
  tags,
  onTagClick,
  activeTags,
  stage,
  onStageClick,
  stageActive,
  max = 3,
  className = "",
}: TagListProps) {
  const undecided = stage === "undecided";
  // With the server's stage the "undecided" chip stands for `decision:proposed`: shown while
  // the row reads undecided, gone once a pin or an edit decided it. Without one (a server a
  // release behind) the tag's own chip reads "undecided" and filters by the tag.
  const listed = stage === undefined ? tags : tags.filter((t) => t !== PROPOSED_TAG);
  if (listed.length === 0 && !undecided) return null;
  const userSaid = tags.includes(USER_TAG);
  const label = (t: string) => tagLabel(t, userSaid);
  // The tags printed in words first; each group keeps its order.
  const ordered = [...listed.filter((t) => label(t) !== t), ...listed.filter((t) => label(t) === t)];
  const room = undecided ? Math.max(0, max - 1) : max;
  const shown = ordered.slice(0, room);
  const rest = ordered.slice(room).map(label);
  return (
    <div
      className={`flex flex-wrap items-center gap-1.5 ${onTagClick || onStageClick ? "pointer-coarse:flex-nowrap" : ""} ${className}`}
    >
      {undecided && (
        <Chip
          label="undecided"
          outline
          tip={UNDECIDED_TIP}
          onClick={onStageClick}
          selected={onStageClick ? !!stageActive : undefined}
          ariaLabel={onStageClick ? "Filter by Undecided" : undefined}
          target={onStageClick ? "overlay" : "none"}
          className="list-row-control min-w-0"
        />
      )}
      {shown.map((t) => (
        <Chip
          key={t}
          label={label(t)}
          outline
          onClick={onTagClick ? () => onTagClick(t) : undefined}
          selected={onTagClick ? (activeTags?.has(t.toLowerCase()) ?? false) : undefined}
          ariaLabel={onTagClick ? `Filter by tag ${label(t)}` : undefined}
          target="overlay"
          className="list-row-control min-w-0"
        />
      ))}
      {rest.length > 0 && (
        <Chip
          label={`+${rest.length}`}
          outline
          ariaLabel={`${rest.length} more tags: ${rest.join(", ")}`}
          tip={rest.join(", ")}
          target="none"
          className="list-row-tip shrink-0"
        />
      )}
    </div>
  );
}
