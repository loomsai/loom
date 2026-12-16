// Marks, parts and checks as the server serves them, for the living-documents specs.
import type { CheckStateOut, MarkOut, PartOut } from "../../api/knowledge";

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
