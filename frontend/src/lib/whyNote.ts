// The Memories list says why each search hit ranked where it did: every non-zero score
// component by magnitude, signed, in plain words. The base scores (`rank_score`,
// `rank_score_raw`, a reranked row's `rank_score_pre_rerank`) and a rerank's trail of
// positions (`rerank_*`) are not reasons, so they are skipped. Four moves count places, not
// score: a reranker's (`rerank_delta`, shown as `reranked`), a memory whose linked code
// changed (`code_changed_places`, shown as `code changed`), a memory that rests on one
// that changed (`upstream_changed_places`, shown as `upstream changed`) and a refuted or
// set-aside memory (`not_current_places`, shown as `not current`). One move down records
// each of the last three that applies with the same places, so it shows once under their
// joined words (`code and upstream changed`, `code changed and not current`). A hit that
// matched an asked entity through another name of its cluster names that name on the
// entity term ("entity (via x)").

export interface WhyTerm {
  /** Plain-language label for the ranking term. */
  label: string;
  /** Signed contribution; positive lifted the hit, negative pushed it down. */
  value: number;
  /** The value counts places (a move), not a score. */
  places?: boolean;
}

const ENTITY = "entity";

// Server component name -> label on this page. A name not listed here is
// shown under its own spelling so a new term is never hidden.
const LABELS: Record<string, string> = {
  key_match_boost_effective: "key match",
  key_match: "key match",
  identifier_match: "identifier",
  date_proximity_boost: "date proximity",
  entity_ann_boost_effective: ENTITY,
  entity_ann_boost: ENTITY,
  set_expansion: "set expansion",
  foreign: "other namespace",
  semantic: "semantic",
  lexical: "lexical",
  reinforcement: "reinforcement",
  recency: "recency",
  trust: "provenance",
};

// Server move term -> label, in the order the moves lead the note.
const MOVES = new Map([
  ["rerank_delta", "reranked"],
  ["code_changed_places", "code changed"],
  ["upstream_changed_places", "upstream changed"],
  ["not_current_places", "not current"],
]);

// The moves down one move records together, each term with the same places.
const MOVED_DOWN = ["code_changed_places", "upstream_changed_places", "not_current_places"];

const SKIP = new Set(["rank_score_raw", "rank_score", "rank_score_pre_rerank"]);
const MIN_ABS = 0.005;

/** Non-zero score components ranked by magnitude, labelled for humans. `entityVia` is the
 *  hit's `entity_via`, the stored name it matched an asked entity through. */
export function whyTerms(components: Record<string, unknown> | null | undefined, entityVia?: string | null): WhyTerm[] {
  if (!components || typeof components !== "object") return [];
  const out: WhyTerm[] = [];
  const moves = new Map<string, WhyTerm>();
  for (const [name, raw] of Object.entries(components)) {
    const move = MOVES.get(name);
    if (move !== undefined) {
      if (typeof raw === "number" && raw !== 0) moves.set(name, { label: move, value: raw, places: true });
      continue;
    }
    if (SKIP.has(name) || name.startsWith("rerank_")) continue;
    if (typeof raw !== "number" || !Number.isFinite(raw)) continue;
    if (Math.abs(raw) < MIN_ABS) continue;
    const label = LABELS[name] ?? name.replace(/_/g, " ");
    out.push({ label: label === ENTITY && entityVia ? `${ENTITY} (via ${entityVia})` : label, value: raw });
  }
  out.sort((a, b) => Math.abs(b.value) - Math.abs(a.value));
  // One move down records every term that applies with the same places: it shows once,
  // under the first term, with their words joined.
  const together = new Map<number, string[]>();
  for (const name of MOVED_DOWN) {
    const value = moves.get(name)?.value;
    if (value !== undefined) together.set(value, [...(together.get(value) ?? []), name]);
  }
  for (const [first, ...rest] of together.values()) {
    const term = moves.get(first);
    if (!term || !rest.length) continue;
    moves.set(first, { ...term, label: movedDownWords([first, ...rest]) });
    for (const name of rest) moves.delete(name);
  }
  // A move counts places, not score: the reranker's, then a stale memory's, then one whose
  // upstream changed, then a refuted or set-aside one's, lead, as in the MCP why note.
  return [...[...MOVES.keys()].flatMap((name) => moves.get(name) ?? []), ...out];
}

/** The words of one move down that recorded each of `names` (`MOVED_DOWN` terms):
 *  `code and upstream changed`, `code changed and not current`. */
function movedDownWords(names: string[]): string {
  const changed = ["code", "upstream"].filter((what) => names.includes(`${what}_changed_places`));
  const words = changed.length ? [`${changed.join(" and ")} changed`] : [];
  if (names.includes("not_current_places")) words.push("not current");
  return words.join(" and ");
}

/** A term as shown: a score lift as `+0.12`, a move in places as `+3`. */
export function termText(t: WhyTerm): string {
  return t.places ? `${t.value >= 0 ? "+" : "-"}${Math.abs(Math.round(t.value))}` : signed(t.value);
}

/** Signed two-decimal rendering: `+0.12`, `-0.05`. */
export function signed(v: number): string {
  return `${v >= 0 ? "+" : "-"}${Math.abs(v).toFixed(2)}`;
}
