/**
 * The filter row of the Library's passage search: the dates of the documents searched, the
 * tags chosen in the list, the folder their addresses start with, the mode, every word and
 * an exact text, and in the mode "Words" the order. The row's state is in the page's
 * address, so a reload and a copied link keep it.
 */
import { memo, useCallback, useId, useMemo, useState } from "react";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { PassageFilters } from "../api";
import { DateRange, dayBound, dayOf } from "../components/DateRange";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import type { RefusedSearchControl } from "../lib/errorWords";
import { FOLDER_LABEL, FOLDER_PLACEHOLDER } from "../lib/passageWords";
import { setViewParam } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";

/** The longest exact text `knowledge.search` takes (`contains`). */
const EXACT_MAX = 200;
/** The longest address prefix `knowledge.search` takes (one entry of `uri_prefix`). */
const FOLDER_MAX = 1024;

/** What the row holds, as the person set it. */
export interface PassageFilterState {
  /** Local days, `YYYY-MM-DD`; "" for no bound. */
  from: string;
  to: string;
  /** Only documents that carry every tag chosen in the list. */
  allTags: boolean;
  /** The mode "Words": match the query's words, not its meaning. */
  words: boolean;
  /** Newest first by the document's date: set in the mode "Words" and sent only there. */
  recent: boolean;
  allWords: boolean;
  exact: string;
  /** Only documents whose address starts with this text. */
  folder: string;
}

// The address keys (the Library's, in `VIEW_QUERY_KEYS` of lib/state.ts, so a navigation
// to the page keeps them), and the value each holds when its filter is on.
export const PASSAGE_FILTER_KEYS = {
  from: "passage_from",
  to: "passage_to",
  allTags: "passage_tags",
  words: "passage_mode",
  recent: "passage_order",
  allWords: "passage_match",
  exact: "passage_text",
  folder: "passage_folder",
} as const;
const ON = { allTags: "all", words: "words", recent: "recent", allWords: "all" } as const;

/** The row's state, read from the address; `set` changes some of it and `clear` drops it
 *  all, each in the current history entry. */
export function usePassageFilters(): {
  state: PassageFilterState;
  set: (patch: Partial<PassageFilterState>) => void;
  clear: () => void;
} {
  const [, setMoves] = useState(0);
  const from = dayOf(useUrlParam(PASSAGE_FILTER_KEYS.from));
  const to = dayOf(useUrlParam(PASSAGE_FILTER_KEYS.to));
  const allTags = useUrlParam(PASSAGE_FILTER_KEYS.allTags) === ON.allTags;
  const words = useUrlParam(PASSAGE_FILTER_KEYS.words) === ON.words;
  const recent = useUrlParam(PASSAGE_FILTER_KEYS.recent) === ON.recent;
  const allWords = useUrlParam(PASSAGE_FILTER_KEYS.allWords) === ON.allWords;
  const exact = (useUrlParam(PASSAGE_FILTER_KEYS.exact) ?? "").slice(0, EXACT_MAX);
  const folder = (useUrlParam(PASSAGE_FILTER_KEYS.folder) ?? "").slice(0, FOLDER_MAX);
  // One object while the address holds the same row, and one `set`: the row is drawn again
  // only when it changes, not at each step of a search.
  const state = useMemo(
    () => ({ from, to, allTags, words, recent, allWords, exact, folder }),
    [from, to, allTags, words, recent, allWords, exact, folder],
  );
  const set = useCallback((patch: Partial<PassageFilterState>) => {
    for (const [key, value] of Object.entries(patch)) {
      const name = key as keyof PassageFilterState;
      const text = typeof value === "string" ? value : value ? ON[name as keyof typeof ON] : "";
      setViewParam(PASSAGE_FILTER_KEYS[name], text || null);
    }
    // The address moved without a navigation: the row is drawn again from it.
    setMoves((n) => n + 1);
  }, []);
  return {
    state,
    set,
    clear: () =>
      set({ from: "", to: "", allTags: false, words: false, recent: false, allWords: false, exact: "", folder: "" }),
  };
}

/** What a search sends for the row: the days as instants, the tags when every one is asked
 *  for, the folder as typed without the spaces around it, every word and the exact text in
 *  both modes, and the order in the mode "Words" alone. A search at a record time is not
 *  ordered by date (`pastTime`). */
export function passageFiltersSent(state: PassageFilterState, tags: string[], pastTime: boolean): PassageFilters {
  return {
    since: dayBound(state.from),
    until: dayBound(state.to, true),
    tagsEvery: state.allTags ? tags : [],
    words: state.words,
    recent: state.words && state.recent && !pastTime,
    allWords: state.allWords,
    contains: state.exact,
    folder: state.folder.trim(),
  };
}

const MODES = [
  { value: "both", label: "Meaning and words" },
  { value: "words", label: "Words" },
] as const;
const ORDERS = [
  { value: "relevance", label: "Most relevant" },
  { value: "recent", label: "Newest at the source" },
] as const;

/** The row. Its controls stay enabled while a search runs: a change starts the next one. */
export const PassageFilterRow = memo(function PassageFilterRow({
  state,
  set,
  tags,
  pastTime,
  refused,
}: {
  state: PassageFilterState;
  set: (patch: Partial<PassageFilterState>) => void;
  /** The tags chosen in the Library's list, as its documents store them. */
  tags: string[];
  /** The search reads at a record time, which takes no order by date. */
  pastTime: boolean;
  /** The server's words for a refusal, under the control its code names. */
  refused: { control: RefusedSearchControl; text: string } | null;
}) {
  const tagsId = useId();
  return (
    <fieldset
      aria-label="Passage filters"
      className="m-0 flex min-w-0 flex-wrap items-start gap-x-6 gap-y-3 border-0 p-0"
    >
      <DateRange
        // Named apart from the list's own range, which the page holds below the toolbar.
        label="Dates searched"
        value={{ from: state.from, to: state.to }}
        onChange={set}
        error={refused?.control === "range" ? refused.text : null}
      />
      <div className="flex min-w-0 items-center gap-2">
        <Switch
          label="All of these tags"
          checked={state.allTags && tags.length > 0}
          disabled={tags.length === 0}
          onCheckedChange={(on) => set({ allTags: on === true })}
          aria-describedby={tagsId}
          orientation="horizontal"
          dir="start"
        />
        <span id={tagsId} className="min-w-0 break-words text-xs text-text-muted">
          {tags.length ? tags.join(", ") : "Filter the list by a tag to search by it."}
        </span>
      </div>
      <div className="w-56 max-w-full">
        <TextField
          label={FOLDER_LABEL}
          value={state.folder}
          maxLength={FOLDER_MAX}
          placeholder={FOLDER_PLACEHOLDER}
          onChange={(folder) => set({ folder })}
        />
      </div>
      <ChoiceGroup
        label="Match"
        inline
        value={state.words ? "words" : "both"}
        onChange={(mode) => set({ words: mode === "words" })}
        options={MODES}
      />
      {state.words && !pastTime && (
        <ChoiceGroup
          label="Order"
          inline
          value={state.recent ? "recent" : "relevance"}
          onChange={(order) => set({ recent: order === "recent" })}
          options={ORDERS}
          error={refused?.control === "order" ? refused.text : null}
        />
      )}
      <Switch
        label="All words"
        checked={state.allWords}
        onCheckedChange={(on) => set({ allWords: on === true })}
        orientation="horizontal"
        dir="start"
      />
      <div className="w-56 max-w-full">
        <TextField
          label="Exact text"
          value={state.exact}
          maxLength={EXACT_MAX}
          onChange={(exact) => set({ exact })}
          placeholder="e.g. ERR-4012"
        />
      </div>
    </fieldset>
  );
});
