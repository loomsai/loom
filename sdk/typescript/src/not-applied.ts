/**
 * Throw when an answer shows that a field the call sent was not applied.
 *
 * A server a release behind serves a call whose field it does not know: it answers 2xx
 * without it, names a top-level field in `ignored_args`, and drops a field of each bulk
 * entry without naming it. Each op's `appliedFields` names the fields to check and the
 * answer field only a server that applied each one sends. The transport checks every 2xx
 * answer (`checkApplied`).
 */

import { NotAppliedError, OlderReplicaError } from "./errors.js";
import { OP_BY_NAME, type OpName } from "./generated/ops.js";
import type { CallResult } from "./transport.js";

/** The guard field: an answer that did not apply it throws `OlderReplicaError`. */
export const GUARD_FIELD = "expected_revision";
// How `appliedFields` writes a field of each item of the request's `entries`.
const EACH = "entries[].";

type Fields = Record<string, unknown>;

function fieldsOf(x: unknown): Fields {
  return x !== null && typeof x === "object" ? (x as Fields) : {};
}

function given(x: unknown): boolean {
  return x !== undefined && x !== null;
}

function carries(body: Fields, field: string): boolean {
  if (!field.startsWith(EACH)) return given(body[field]);
  const name = field.slice(EACH.length);
  return Array.isArray(body.entries) && body.entries.some((e) => given(fieldsOf(e)[name]));
}

/** The fields of `sent` the answer names in `ignored_args`, in `sent`'s order. */
export function notApplied(answer: unknown, sent: readonly string[]): string[] {
  const ignored = fieldsOf(answer).ignored_args;
  return Array.isArray(ignored) ? sent.filter((f) => ignored.includes(f)) : [];
}

/**
 * The fields of `checked` the body carries with a value: a top-level field present and not
 * null; `entries[].f` when some entry carries `f` not null.
 */
export function sentFields(checked: Readonly<Record<string, string>>, body: unknown): string[] {
  const asked = fieldsOf(body);
  return Object.keys(checked).filter((f) => carries(asked, f));
}

/**
 * Throw when the answer shows a field of the op's `appliedFields` the body sent was not
 * applied: its proof field is absent or null, or `ignored_args` names it.
 * `OlderReplicaError` when `expected_revision` is among them, else `NotAppliedError`;
 * `stored` is true for an op that is not read-only.
 */
export function checkApplied(op: string, body: unknown, result: CallResult<unknown>): void {
  const spec = OP_BY_NAME[op as OpName];
  const checked = spec?.appliedFields;
  if (!checked) return;
  const sent = sentFields(checked, body);
  const answer = fieldsOf(result.data);
  const ignored = notApplied(answer, sent);
  const missing = sent.filter((f) => {
    const proof = checked[f];
    return ignored.includes(f) || (proof !== "" && !given(answer[proof]));
  });
  if (missing.length === 0) return;
  const stored = !spec.readOnly;
  const names = missing.map((f) => (f.startsWith(EACH) ? f.slice(EACH.length) : f));
  const opts = { op, status: result.status, requestId: result.requestId };
  if (names.includes(GUARD_FIELD)) {
    throw new OlderReplicaError(
      `${op}: stored without the expected_revision check by an older replica; read it back`,
      names,
      stored,
      opts,
    );
  }
  throw new NotAppliedError(
    `${op}: this server does not support ${names.join(", ")}; it ${stored ? "stored the write" : "answered"} ` +
      `without ${names.length === 1 ? "it" : "them"}`,
    names,
    stored,
    opts,
  );
}
