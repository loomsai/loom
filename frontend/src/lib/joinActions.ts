import type { JoinResponse } from "../api";
import { joinMembership, leaveMembership, withdrawRequest } from "./membership";
import { toast, toastError } from "../components/Toast";
import { confirmAction } from "../components/ConfirmDialog";
import { invalidateShared } from "./sharedReads";

/**
 * One join, one wording.
 *
 * A code index and a tracker source are joined through the same ops —
 * `namespace.join`, `namespace.cancel_request`, `namespace.leave` — and a
 * person reads the same sentences whichever kind of card they clicked. The
 * Repositories view's `useJoinActions` (code facet) and `useRecordActions` (record
 * facet) both call these; the toast and confirm copy lives here and nowhere else, and
 * each drops the shared list_mine read the change makes stale.
 *
 * `JoinState` is where the caller stands on one namespace, derived from the
 * server's standing fields and nothing else:
 *   member   — a role the gate admits a read with: the caller's own live grant, or one
 *              read through a creator (an inheriting account's, or a delegated token's)
 *              — `my_role` on a code branch, `held_role` on a tracker namespace
 *   pending  — a request on file
 *   held     — a grant of the caller's own that admits no read (a delegated token's own,
 *              which its gate reads only on a restricted namespace its claim names, beside
 *              its creator's grant): no join changes it, a leave ends it
 *   open     — not joined; the rule admits a reader at once
 *   approval — not joined; a maintainer approves
 *   closed   — not joinable from here: by the namespace's rule, or because the join of
 *              the caller's own would admit nothing (`joinsThroughCreator`)
 */
export type JoinState = "member" | "pending" | "held" | "open" | "approval" | "closed";
export type JoinPolicy = "open" | "approval" | "closed";

/** Whether a delegated token (whoami's `delegated`) is admitted by the account that created
 *  it alone: everywhere but a restricted namespace its gate reads only that account's grant
 *  (`authz._check_delegated`), so a join or request of the token's own admits nothing and
 *  the account joins. */
export function joinsThroughCreator(delegated: boolean, classification: string | undefined): boolean {
  return delegated && classification !== "restricted";
}

/** Where a delegated token is told its creator joins: its own join would admit nothing. A
 *  closed rule admits no join at all, so its chip keeps the rule's own hint. */
export function creatorJoins(
  joinPolicy: string | undefined,
  classification: string | undefined,
  delegated: boolean,
): boolean {
  return joinPolicy !== "closed" && joinsThroughCreator(delegated, classification);
}

export function joinState(input: {
  member: boolean;
  pending: boolean;
  held?: boolean;
  join_policy?: JoinPolicy | "";
}): JoinState {
  if (input.member) return "member";
  if (input.pending) return "pending";
  if (input.held) return "held";
  if (input.join_policy === "closed") return "closed";
  return input.join_policy === "open" ? "open" : "approval";
}

/** What a join, request, withdraw or leave names: the namespace plus the
 *  words a person knows it by ("Acme/widgets @ main", "tracker-jira"). */
export interface JoinTarget {
  org: string;
  namespace: string;
  label: string;
}

export type JoinRole = "viewer" | "admin";

/** `namespace.join`; the toast says whether the reader is in or queued. */
export async function joinTarget(t: JoinTarget, role: JoinRole = "viewer"): Promise<JoinResponse | null> {
  try {
    const res = await joinMembership(t.org, t.namespace, { role });
    invalidateShared("mine:");
    if (res.status === "pending") {
      const n = (res.pending_admins || []).length;
      const what = role === "admin" ? "Maintainer role requested" : "Access requested";
      toast(`${what} for ${t.label}${n ? ` · ${n} maintainer${n === 1 ? "" : "s"} notified` : ""}`, "ok");
    } else {
      toast(`Joined ${t.label} · read-only`, "ok");
    }
    return res;
  } catch (e) {
    toastError(`Couldn't join ${t.label}`, e);
    return null;
  }
}

/** Confirm, then `namespace.cancel_request`. Resolves true when withdrawn. */
export async function withdrawTarget(t: JoinTarget): Promise<boolean> {
  if (
    !(await confirmAction({
      title: `Withdraw your request for ${t.label}?`,
      message: "The maintainers stop seeing it. You can ask again any time.",
      confirmLabel: "Withdraw request",
    }))
  )
    return false;
  try {
    await withdrawRequest(t.org, t.namespace);
    invalidateShared("mine:");
    toast(`Request withdrawn for ${t.label}`, "ok");
    return true;
  } catch (e) {
    toastError(`Couldn't withdraw the request for ${t.label}`, e);
    return false;
  }
}

/** What leaving a grant this token does not read with ends. */
export const LEAVE_HELD = "Your own grant here ends; what this token reads does not change.";

/** Confirm, then `namespace.leave`; `held`: the grant admits this token no read. Resolves
 *  true when left. */
export async function leaveTarget(t: JoinTarget, held = false): Promise<boolean> {
  if (
    !(await confirmAction({
      title: `Leave ${t.label}?`,
      message: held
        ? LEAVE_HELD
        : "You stop seeing this index and new tokens no longer include it. You can join again any time.",
      confirmLabel: "Leave",
    }))
  )
    return false;
  try {
    await leaveMembership(t.org, t.namespace);
    invalidateShared("mine:");
    toast(`Left ${t.label}`, "ok");
    return true;
  } catch (e) {
    toastError(`Couldn't leave ${t.label}`, e);
    return false;
  }
}
