// The audit-log read and the parse of a row's subject. Apart from audit.ts, whose
// retirement probe the sidebar imports at boot: only pages read the log, so this module
// loads with them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

export interface AuditEntry {
  ts: string;
  event_type: string;
  actor: string;
  /** JSON text of the operation's input (`AuditListRow.subject`); parse before reading. */
  subject: string;
  request_id: string;
  /** The namespace the row was written in; an org-wide read spans several. */
  namespace?: string;
  row_hash?: string;
}

export async function listAuditLog(
  id: Pick<Identity, "org"> & { namespace?: string },
  opts: {
    limit?: number;
    event_type?: string;
    /** Only rows whose actor is exactly one of these, at most 20, sent as given. */
    actor?: string[];
    since?: string;
    fields?: string[];
    cursor?: string;
  } & RequestOpts = {},
  // `ignored_args`: the inputs the server did not know and so did not apply.
): Promise<{ rows: AuditEntry[]; next_cursor?: string | null; ignored_args?: string[] }> {
  const body: Record<string, unknown> = {
    org: id.org,
    limit: opts.limit ?? 100,
    // The fields the caller reads; unset, every field.
    ...(opts.fields ? { fields: opts.fields } : {}),
  };
  // A time bound. The table is sorted by event type before time, so an unbounded "newest
  // 100" reads the scope's whole recent history (~9 MB for a 27 kB page).
  if (opts.since) body["since"] = opts.since;
  // namespace omitted = org-wide (handler scopes platform admins to
  // all, regular users to their accessible namespaces).
  if (id.namespace) body["namespace"] = id.namespace;
  if (opts.event_type) body["event_type"] = opts.event_type;
  // The op refuses an empty list: no actor filter is no field.
  if (opts.actor && opts.actor.length > 0) body["actor"] = opts.actor;
  // The previous page's `next_cursor`: the next, older page.
  if (opts.cursor) body["cursor"] = opts.cursor;
  return post("/v1/audit.list", body, opts.signal);
}

/** An audit row's `subject` JSON as an object; {} when it is not one. */
export function parseAuditSubject(raw: string): Record<string, unknown> {
  try {
    const v: unknown = JSON.parse(raw);
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}
