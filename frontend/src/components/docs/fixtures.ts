// Marks, parts and checks as the server serves them, for the living-documents specs.
import type { CheckStateOut, DecisionPartOut, MarkOut, PartOut } from "../../api/knowledge";

export const COMMIT = "0123456789abcdef0123456789abcdef01234567";
export const FIRST = "fedcba9876543210fedcba9876543210fedcba98";

export const part = (over: Partial<PartOut> = {}): PartOut => ({
  key: "sym:parse_config",
  kind: "symbol",
  channel: "frontmatter",
  declared: "parse_config",
  declared_in: "covers",
  state: "changed",
  repo: "r-1",
  change_readable: true,
  change_kind: "body",
  latest_commit: COMMIT,
  place: { path: "src/config.py", name: "parse_config", start_line: 10, end_line: 40 },
  opened_at: "2026-12-01T10:00:00Z",
  ...over,
});

export const mark = (over: Partial<MarkOut> = {}): MarkOut => ({
  mark_id: "m-1",
  cause: "code",
  section: "Setup > Config",
  state: "open",
  demotes: true,
  sorts_last: false,
  repos: ["r-1"],
  change_readable: true,
  first_commit: COMMIT,
  latest_commit: COMMIT,
  latest_commit_author: "dana",
  since: "2026-12-01T10:00:00Z",
  changed_at: "2026-12-02T10:00:00Z",
  parts: [part()],
  note: "parse_config changed in src/config.py; fix the text in docs/setup.md.",
  trust: "possibly_stale",
  line: 0,
  ...over,
});

export const check = (over: Partial<CheckStateOut> = {}): CheckStateOut => ({
  repo: "r-1",
  state: "checked",
  name: "acme/api",
  code_namespace: "code-acme-api",
  checked_commit: COMMIT,
  note: "acme/api: checked at 0123456789ab.",
  ...over,
});

export const D_KEY = "decision:3f9a0c2e7b1d4a55";
export const D2_KEY = "decision:77c2d1e09a4b6f18";
export const D_SCENARIO = "Retry delay for failed upload parts";
export const D2_SCENARIO = "Exponential backoff for part retries";

/** A readable decision part of a document in `team-arch` resting on a decision in
 *  `code-shop`: D superseded by D2 unless `decision` says otherwise. */
export const decisionPart = (decision: Partial<DecisionPartOut> = {}): PartOut => ({
  key: `code-shop/${decision.key ?? D_KEY}`,
  kind: "decision",
  channel: "frontmatter",
  declared: "",
  state: decision.change_kind === "revised" || decision.change_kind === "outcome_recorded" ? "revised" : "deleted",
  opened_at: "2026-12-14T10:00:00Z",
  decision: {
    readable: true,
    namespace: "code-shop",
    key: D_KEY,
    change_kind: "superseded",
    changed_at: "2026-12-14T10:00:00Z",
    scenario: D_SCENARIO,
    successor: `code-shop/${D2_KEY}`,
    successor_readable: true,
    successor_scenario: D2_SCENARIO,
    version_seen: 3,
    version_now: 4,
    ...decision,
  },
});

/** A decision part as a reader who may not read its decision is served it (`unread`: one
 *  whose decision could not be read just now): no key, no kind, no text. */
export const hiddenPart = (n: number, unread = false): PartOut => ({
  key: `hidden:${n}`,
  kind: "decision",
  declared: "",
  state: "deleted",
  change_readable: false,
  opened_at: "2026-12-14T10:00:00Z",
  decision: { readable: false, unread, namespace: "", key: "", change_kind: "" },
});

export const CANNOT_CHECK_DECISIONS =
  "Only someone who can read the decisions this document names can check this; ask a steward who can";

/** A document-level decision mark over `parts`. */
export const decisionMark = (parts: PartOut[], over: Partial<MarkOut> = {}): MarkOut =>
  mark({
    mark_id: "dm-1",
    cause: "decision",
    section: "",
    state: "deleted",
    repos: [],
    change_readable: parts.every((p) => p.decision?.readable),
    first_commit: "",
    latest_commit: "",
    latest_commit_author: "",
    parts,
    note: `Decision superseded: this document rests on "${D_SCENARIO}" (code-shop/${D_KEY}), superseded on 2026-12-14.`,
    cannot_check_note: parts.some((p) => !p.decision?.readable) ? CANNOT_CHECK_DECISIONS : "",
    ...over,
  });
