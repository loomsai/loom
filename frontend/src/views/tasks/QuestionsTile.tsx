import { Tip } from "../../components/ui";
import type { Fleet } from "../../lib/fleet";
import type { QuestionCounts } from "../../lib/questions";
import { rel } from "../../lib/tasks";

/** Why the tile, or a phone's menu item, goes nowhere: the fleet holds no open question. */
export const NO_QUESTIONS = "No open questions in your namespaces";

/** The tile's words: the count for the viewer, the age of the oldest, the count for anyone. */
function questionsTileWords(q: QuestionCounts, now: number): { oldest: string; inAll: string } {
  return {
    oldest: q.oldestForMe ? `oldest ${rel(q.oldestForMe, now)}` : "",
    inAll: q.all > q.forMe ? `${q.all} in all` : "",
  };
}

/**
 * The fifth tile, beside "Needs you": the open questions agents asked the viewer across
 * the namespaces they read (`lib/fleet.ts`), the age of the oldest and, when more wait
 * for others, how many in all. A press opens the question inbox that holds the oldest one
 * for the viewer. Not a filter: it goes to an inbox, so it is a plain button. Before the
 * first count it shows "–"; with no open question it stays in view, unavailable, saying so.
 */
export function QuestionsTile({
  questions,
  settled,
  now,
  onPress,
}: {
  questions: QuestionCounts;
  /** A count has landed. */
  settled: boolean;
  now: number;
  onPress: () => void;
}) {
  const none = settled && questions.inboxes.length === 0;
  const words = questionsTileWords(questions, now);
  const name = settled
    ? [`Questions for you: ${questions.forMe}`, words.oldest, words.inAll].filter(Boolean).join(", ")
    : "Questions for you: not loaded";
  const tile = (
    <button
      type="button"
      className="tq-tile"
      data-zero={settled && questions.forMe === 0}
      disabled={!settled}
      aria-disabled={none ? "true" : undefined}
      aria-label={name}
      onClick={() => {
        if (!none) onPress();
      }}
    >
      <span className="lbl">Questions for you</span>
      <span className="n tabular">{settled ? questions.forMe : "–"}</span>
      {(words.oldest || words.inAll) && (
        <span className="hint">
          {words.oldest}
          {words.oldest && words.inAll && <br />}
          {words.inAll}
        </span>
      )}
    </button>
  );
  return none ? <Tip content={NO_QUESTIONS}>{tile}</Tip> : tile;
}

/** "Counting 20 of 34 namespaces": the fleet was cut at its limit. Null when it was not. */
export function fleetCutWords(fleet: Fleet): string | null {
  return fleet.total > fleet.namespaces.length
    ? `Counting ${fleet.namespaces.length} of ${fleet.total} namespaces`
    : null;
}
