// The cursor lease: one hand-off in flight per session cursor. A hand-off
// takes the lease before it reads its cursor and its flusher releases it once
// the post's outcome is known and any rollback is done, so a second Stop or
// compaction that fires meanwhile finds it held and leaves its turns after the
// cursor for the next hand-off. Without it, a slow post that failed after a
// later hand-off moved the cursor could not roll back, and that window would
// be lost.
//
// The lease is a state file (`loom-<kind>-lease-<hash>.json`, mode 0600)
// created with O_EXCL. It holds a random id, so only its holder removes it,
// and `until`, past which a holder that died is taken over. A file that does
// not parse (a write cut short) is taken over once its mtime is
// UNREADABLE_LEASE_MS old. Two hand-offs that find one lease stale at once can
// both take it; the extractor's duplicate handling absorbs the window sent
// twice.

import crypto from "node:crypto";
import fs from "node:fs";

import { readJsonFile, removeFile, sessionStatePath } from "./tmp-state.mjs";

/** Added to a hand-off's request bound for its lease's `until`. */
export const LEASE_SLACK_MS = 10_000;
/** How old a lease file that does not parse must be before it is taken over. */
export const UNREADABLE_LEASE_MS = 10_000;
export const LEASE_POLL_MS = 100;

/** @typedef {{v: 1, id: string, pid: number, trigger: string, at: number, until: number}} Lease
 *  @typedef {{ok: true, path: string, lease: Lease} | {ok: false, held: Lease|null}} LeaseTake */

/** The lease file of this session's `kind` cursor ("memory" or "brief"). */
export function leasePath(kind, sid, { tmp } = {}) {
  return sessionStatePath(`${kind}-lease`, sid, { ext: ".json", tmp });
}

/** The lease at `path`, or null when it is missing, not a regular file of
 *  ours, or not a Lease. */
export function readLease(path) {
  const lease = readJsonFile(path, null);
  return lease?.v === 1 &&
    typeof lease.id === "string" &&
    lease.id &&
    Number.isFinite(lease.at) &&
    Number.isFinite(lease.until)
    ? lease
    : null;
}

/** Whether a lease may be taken over: past its `until`, or unreadable and its
 *  file last written more than UNREADABLE_LEASE_MS ago. */
export function leaseStale(lease, mtimeMs, now = Date.now()) {
  return lease ? now > lease.until : now - mtimeMs > UNREADABLE_LEASE_MS;
}

/**
 * Take this session's `kind` lease, held for `holdMs` from `now`. A live lease
 * answers `{ok: false, held}`; so does a tmp dir that refuses the file or its
 * write (the file is removed), or anything but a regular file at the path,
 * with `held` null. A stale lease is removed and the take tried once more.
 * @returns {LeaseTake}
 */
export function takeLease(kind, sid, { trigger = "", holdMs, now = Date.now(), tmp, pid = process.pid } = {}) {
  // Without a bound `until` would be written as null: a lease every other hand-off reads as busy.
  if (!(Number.isFinite(holdMs) && holdMs > 0)) throw new TypeError(`holdMs must be a positive number: ${holdMs}`);
  const path = leasePath(kind, sid, { tmp });
  const lease = { v: 1, id: crypto.randomBytes(6).toString("hex"), pid, trigger, at: now, until: now + holdMs };
  const c = fs.constants;
  for (let attempt = 0; attempt < 2; attempt++) {
    let fd;
    try {
      fd = fs.openSync(path, c.O_WRONLY | c.O_CREAT | c.O_EXCL | (c.O_NOFOLLOW ?? 0), 0o600);
    } catch (e) {
      if (e?.code !== "EEXIST") return { ok: false, held: null };
    }
    if (fd !== undefined) {
      try {
        try {
          fs.writeSync(fd, JSON.stringify(lease));
        } finally {
          fs.closeSync(fd);
        }
        return { ok: true, path, lease };
      } catch {
        // Ours, but cut short: left behind, it would refuse every hand-off
        // until it is UNREADABLE_LEASE_MS old.
        removeFile(path);
        return { ok: false, held: null };
      }
    }
    let st;
    try {
      st = fs.lstatSync(path);
    } catch {
      continue; // released between the open and here
    }
    // A planted symlink or directory is never removed.
    if (!st.isFile()) return { ok: false, held: null };
    const held = readLease(path);
    if (!leaseStale(held, st.mtimeMs, now)) return { ok: false, held };
    removeFile(path);
  }
  return { ok: false, held: readLease(path) };
}

/** takeLease, tried again every LEASE_POLL_MS until it is taken or `waitMs` has
 *  passed. Each try reads the clock (no `now` is passed on), so a lease taken
 *  after a wait still holds for `holdMs` from its take.
 *  @returns {Promise<LeaseTake>} */
export async function waitLease(kind, sid, { waitMs = 0, trigger, holdMs, tmp, pid } = {}) {
  const end = Date.now() + waitMs;
  for (;;) {
    const got = takeLease(kind, sid, { trigger, holdMs, tmp, pid });
    const left = end - Date.now();
    if (got.ok || left <= 0) return got;
    await new Promise((resolve) => setTimeout(resolve, Math.min(LEASE_POLL_MS, left)));
  }
}

/** Remove the lease at `path` only when it is the one with `id`; true when removed. */
export function releaseLease(path, id) {
  return readLease(path)?.id === id && removeFile(path);
}
