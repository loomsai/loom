/**
 * Throw when an answer shows that a field the call sent was not applied.
 *
 * A server a release behind serves a call whose field it does not know: it answers 2xx
 * without it, names a top-level field in `ignored_args`, and drops a field of each bulk
 * entry without naming it. Each op's `appliedFields` names the fields to check and the
 * answer field only a server that applied each one sends. The transport checks every 2xx
 * answer (`checkApplied`). The Python, Ruby, Rust and Go SDKs run the same rule, held to
 * `sdk/testdata/not_applied_vectors.json`.
 */

import { type LoomErrorOptions, NotAppliedError, OlderReplicaError } from "./errors.js";
import { OP_BY_NAME, type OpName } from "./generated/ops.js";
import type { CallResult } from "./transport.js";

/** The guard field: an answer that did not apply it throws `OlderReplicaError`. */
export const GUARD_FIELD = "expected_revision";
/** The field a reply echoes with the audience it was read for. */
export const AUDIENCE = "audience";
/** The request header that names the audience; an op whose `appliedFields` names `audience` counts a non-blank one as an audience sent. */
export const AUDIENCE_HEADER = "X-Loom-Audience";
// How `appliedFields` writes a field of each item of the request's `entries`.
const EACH = "entries[].";

type Fields = Record<string, unknown>;

function fieldsOf(x: unknown): Fields {
  return x !== null && typeof x === "object" ? (x as Fields) : {};
}

function given(x: unknown): boolean {
  return x !== undefined && x !== null;
}

function bare(field: string): string {
  return field.startsWith(EACH) ? field.slice(EACH.length) : field;
}

function carries(body: Fields, field: string): boolean {
  if (!field.startsWith(EACH)) return given(body[field]);
  const name = bare(field);
  return Array.isArray(body.entries) && body.entries.some((e) => given(fieldsOf(e)[name]));
}

/** The fields of `sent` the answer names in `ignored_args`, in `sent`'s order. */
export function notApplied(answer: unknown, sent: readonly string[]): string[] {
  const ignored = fieldsOf(answer).ignored_args;
  return Array.isArray(ignored) ? sent.filter((f) => ignored.includes(f)) : [];
}

/** Whether the request carried a non-blank `X-Loom-Audience` header, named in any case. */
export function audienceSent(requestHeaders: Readonly<Record<string, string>>): boolean {
  const key = AUDIENCE_HEADER.toLowerCase();
  return Object.entries(requestHeaders).some(
    ([name, value]) => name.toLowerCase() === key && String(value).trim() !== "",
  );
}

/**
 * The fields of `checked` the body carries with a value: a top-level field present and not
 * null; `entries[].f` when some entry carries `f` not null; `audience` also when the request
 * carried a non-blank `X-Loom-Audience` header (`audienceHeader`).
 */
export function sentFields(checked: Readonly<Record<string, string>>, body: unknown, audienceHeader = false): string[] {
  const asked = fieldsOf(body);
  return Object.keys(checked).filter((f) => carries(asked, f) || (f === AUDIENCE && audienceHeader));
}

/**
 * The sent fields of `checked` (`sentFields`) the answer shows were not applied, in
 * `checked`'s order: `ignored_args` names it (the bare name of `entries[].f`), or its proof
 * field is absent or null. Each keeps its `entries[].` prefix.
 */
export function missingFields(
  checked: Readonly<Record<string, string>>,
  body: unknown,
  answer: unknown,
  audienceHeader: boolean,
): string[] {
  const got = fieldsOf(answer);
  const ignored = Array.isArray(got.ignored_args) ? got.ignored_args : [];
  return sentFields(checked, body, audienceHeader).filter((f) => {
    const proof = checked[f] ?? "";
    return ignored.includes(bare(f)) || (proof !== "" && !given(got[proof]));
  });
}

/**
 * The error for an answer of `op` that did not apply `fields` (bare names):
 * `OlderReplicaError` when `expected_revision` is among them, else `NotAppliedError` with
 * the message every Loom SDK prints. `stored` is true when the write stood.
 */
export function notAppliedError(
  op: string,
  fields: readonly string[],
  stored: boolean,
  opts: LoomErrorOptions = {},
): NotAppliedError {
  const withOp = { op, ...opts };
  if (fields.includes(GUARD_FIELD)) {
    return new OlderReplicaError(
      `${op}: stored without the expected_revision check by an older replica; read it back`,
      fields,
      stored,
      withOp,
    );
  }
  return new NotAppliedError(
    `${op}: this server does not support ${fields.join(", ")}; it ${stored ? "stored the write" : "answered"} ` +
      `without ${fields.length === 1 ? "it" : "them"}`,
    fields,
    stored,
    withOp,
  );
}

/**
 * Throw when the answer shows a field of the op's `appliedFields` the request sent was not
 * applied (`missingFields`); `requestHeaders` are the headers it went out with. `stored` is
 * true for an op that is not read-only.
 */
export function checkApplied(
  op: string,
  body: unknown,
  result: CallResult<unknown>,
  requestHeaders: Readonly<Record<string, string>> = {},
): void {
  const spec = OP_BY_NAME[op as OpName];
  const checked = spec?.appliedFields;
  if (!checked) return;
  const missing = missingFields(checked, body, result.data, audienceSent(requestHeaders));
  if (missing.length === 0) return;
  throw notAppliedError(op, missing.map(bare), !spec.readOnly, { status: result.status, requestId: result.requestId });
}
