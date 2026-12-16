// The Runs rail badge's read: how many of the viewer's own runs need them, across the
// namespaces every person surface reads. Shell code, beside the sidebar that draws it.
import { useCallback, useEffect, useRef } from "react";
import { runsNeedingYou } from "../api/runsNeedYou";
import { readSession, useAfterPaint, writeSession } from "../lib/afterPaint";
import { fleetView } from "../lib/fleet";
import { useVisiblePoll } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";

// A remembered count is shown until the refresh replaces it: two poll intervals.
const SESSION_TTL_MS = 120_000;
const POLL_MS = 60_000;

/** Reads the count after paint, then every minute while the tab is visible, and writes it to
 *  the store (`runsNeedYou`). Nothing is read until the fleet is known and holds a namespace
 *  (`fleetView`). A server without the op shows no badge; any other failure keeps the last
 *  count; an answer for a fleet the shell has left, or that a newer read overtook, is dropped. */
export function useRunsBadge(): void {
  const identity = useStore((s) => s.identity);
  const whoami = useStore((s) => s.whoami);
  const myNamespaces = useStore((s) => s.myNamespaces);
  const membershipSettled = useStore((s) => s.membershipSettled);
  const view = identity && whoami ? fleetView(myNamespaces, membershipSettled, identity.namespace) : null;
  const org = identity?.org ?? "";
  // The read's whole identity as one string: names hold no comma (NAMESPACE_NAME). In
  // code-point order: the fleet puts the selected namespace first, and a switch that keeps
  // the set keeps the count and reads nothing again.
  const names = view?.kind === "ready" ? [...view.fleet.namespaces].sort().join(",") : "";
  const key = names ? `runs_badge:${org}|${names}` : "";
  const keyNow = useRef(key);
  keyNow.current = key;

  // Another fleet shows what this tab last counted for it, if recent, else no badge.
  useEffect(() => {
    useStore.setState({ runsNeedYou: key ? readSession<number | null>(key, SESSION_TTL_MS) : null });
  }, [key]);

  const newest = useRef(0);
  const refresh = useCallback(() => {
    if (!key) return;
    const mine = ++newest.current;
    const current = () => newest.current === mine && keyNow.current === key;
    runsNeedingYou(org, names.split(","))
      .then((n) => {
        if (!current()) return;
        writeSession(key, n);
        useStore.setState({ runsNeedYou: n });
      })
      .catch((e: unknown) => {
        if (current() && isOpAbsent(e)) useStore.setState({ runsNeedYou: null });
      });
  }, [key, org, names]);
  useAfterPaint(refresh, [refresh], key !== "");
  useVisiblePoll(refresh, POLL_MS, key !== "");
}
