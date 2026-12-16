import { useEffect, useRef, useState } from "react";
import { BusyButton } from "../components/ui/BusyButton";
import { listConnections, type ConnectionEntry, type ConnectionKind } from "../api/connections";
import { Alert } from "../components/ui/Alert";
import { ExternalLink } from "../components/ui/ExternalLink";
import { Loading } from "../components/ui/Loading";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { useStore } from "../lib/state";
import { PROVIDER_LABELS } from "../lib/connections";
import { canCallOwnConnections } from "../lib/ownConnections";

/** Refresh renews the stamp, and so invalidates a prior probe, even when consent returns
 *  the same display email. A re-read on window focus renews it only when the entry differs
 *  or the read fails, so switching windows keeps a Check that still holds. */
export function useSourceAccount(org: string, kind: ConnectionKind | null, enabled: boolean) {
  const whoami = useStore((s) => s.whoami);
  const identityOrg = useStore((s) => s.identity?.org);
  const authed = useStore((s) => s.authed);
  const expired = useStore((s) => s.sessionExpired);
  const allowed = authed && !expired && identityOrg === org && canCallOwnConnections(whoami) && whoami?.org === org;
  const scope = JSON.stringify([org, whoami?.subject, kind, enabled, allowed]);
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const sequence = useRef(0);
  const forced = useRef(false);
  const [nonce, setNonce] = useState(0);
  const [state, setState] = useState<{
    scope: string;
    entry?: ConnectionEntry;
    error?: unknown;
    reading: boolean;
    version: number;
  }>({ scope: "", reading: true, version: 0 });
  const latest = useRef(state);
  latest.current = state;
  const reload = () => {
    forced.current = true;
    setNonce((n) => n + 1);
  };
  useEffect(() => {
    if (!enabled || !allowed) return;
    const refresh = () => setNonce((n) => n + 1);
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [enabled, allowed]);
  useAbortableEffect(
    async (signal, live) => {
      if (!enabled || !allowed || !kind) return;
      const prior = latest.current;
      const quiet = !forced.current && prior.scope === scope && !prior.reading && !prior.error;
      forced.current = false;
      const version = quiet ? prior.version : ++sequence.current;
      if (!quiet) setState({ scope, reading: true, version });
      try {
        const result = await listConnections(org, { signal });
        if (!live() || currentScope.current !== scope) return;
        const entry = result.connections.find((e) => e.kind === kind);
        if (quiet && JSON.stringify(entry) === JSON.stringify(prior.entry)) return;
        setState({ scope, entry, reading: false, version: quiet ? ++sequence.current : version });
      } catch (error) {
        // A failed re-read keeps the entry it had, so the account still reads as itself.
        if (live() && currentScope.current === scope)
          setState({
            scope,
            entry: quiet ? prior.entry : undefined,
            error,
            reading: false,
            version: quiet ? ++sequence.current : version,
          });
      }
    },
    [scope, nonce],
  );
  const current = state.scope === scope;
  const entry = current ? state.entry : undefined;
  const reading = allowed && (!current || state.reading);
  const error = current ? state.error : undefined;
  return {
    allowed,
    expired,
    entry,
    reading,
    reload,
    error,
    ready: allowed && current && !reading && !error && entry?.connected === true && entry.connect_available !== false,
    stamp: JSON.stringify([scope, state.version]),
  };
}

export function SourceAccountField({
  kind,
  account,
}: {
  kind: ConnectionKind;
  account: ReturnType<typeof useSourceAccount>;
}) {
  const label = PROVIDER_LABELS[kind];
  if (account.expired) return <p role="status">Your session ended: sign in again to choose your connected account.</p>;
  if (!account.allowed) return <p role="status">Sign in with a personal account to choose your connected account.</p>;
  return (
    <section aria-label="Source account" aria-busy={account.reading} className="space-y-2 text-sm">
      {account.reading && <Loading label="Loading your connected account" layout="inline" />}
      {!!account.error && <Alert role="alert" state="danger" text={humanizeError(account.error, { read: true })} />}
      {!account.reading && !account.error && (
        <p role="status">
          {account.entry?.connect_available === false
            ? `An operator must configure ${label} connections on this deployment before you can use this account.`
            : account.entry?.connected
              ? `Using ${account.entry.account_email || `your ${label} account`}.`
              : account.entry?.stored
                ? `Your ${label} connection is stored but cannot be used now: reconnect it to continue.`
                : `Connect your ${label} account to continue.`}
        </p>
      )}
      {!account.reading && account.entry?.connect_available !== false && (
        <div>
          <ExternalLink href={`/settings/connected-accounts?kind=${kind}`}>
            {account.entry?.connected || account.entry?.stored ? `Manage ${label} connection` : `Connect ${label}`}
          </ExternalLink>
        </div>
      )}
      {/* Only once the read says the account can be connected and is not. */}
      {!account.reading &&
        !account.error &&
        account.entry?.connect_available !== false &&
        !account.entry?.connected &&
        !account.entry?.stored && (
          <p className="text-xs text-text-muted">
            After connecting, return to this tab. Your source details stay here.
          </p>
        )}
      <BusyButton type="secondary" htmlType="button" busy={account.reading} onClick={account.reload}>
        Refresh account
      </BusyButton>
    </section>
  );
}
