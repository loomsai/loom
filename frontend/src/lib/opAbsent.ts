import { ApiError } from "./errors";

/** An absent op is a stated result, never an error banner. The transport answers an op
 *  this deployment does not serve with 404, or with an unknown-op code. */
export function isOpAbsent(err: unknown): boolean {
  if (!(err instanceof ApiError)) return false;
  if (err.status === 404 || err.status === 405) return true;
  return /^(UNKNOWN_OP|OP_NOT_FOUND|NOT_FOUND|UNKNOWN_OPERATION)$/.test(err.code);
}

/** `isOpAbsent` for an op whose own 404 says the thing it names is missing: that answer
 *  carries the server's code, while a path the server does not serve carries none. */
export function isOpAbsentNotMissing(err: unknown): boolean {
  return isOpAbsent(err) && !(err instanceof ApiError && err.code === "RESOURCE_NOT_FOUND");
}
