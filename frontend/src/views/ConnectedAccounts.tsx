import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import {
  CONNECTION_KINDS,
  disconnectConnection,
  listConnections,
  startConnection,
  type ConnectionEntry,
  type ConnectionKind,
} from "../api/connections";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { Loading, PageHeader } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { SectionHeading } from "../components/ui/SectionHeading";
import { Unavailable } from "../components/ui/Unavailable";
import { PageContainer } from "../layout/PageContainer";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { goToConnectionConsent } from "../lib/navigation";
import { urlParam, useStore } from "../lib/state";
import { PROVIDER_LABELS } from "../lib/connections";
import { canCallOwnConnections } from "../lib/ownConnections";
import { isAuthDisabled } from "../api";

export function ConnectedAccounts() {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org ?? "");
  const authed = useStore((s) => s.authed);
  const expired = useStore((s) => s.sessionExpired);
  const setView = useStore((s) => s.setView);
  const available = authed && !expired && canCallOwnConnections(whoami) && whoami?.org === org;

  return (
    <PageContainer>
      <PageHeader
        title="Connected accounts"
        actions={
          <Button type="secondary" htmlType="button" onClick={() => setView("setup")}>
            Back to settings
          </Button>
        }
      />
      <p className="max-w-2xl text-sm text-text-muted mb-5">
        Connect your own account to use it with document sources. These connections belong to you in this organization.
      </p>
      {available && whoami?.subject ? (
        <OwnConnections key={JSON.stringify([org, whoami.subject])} org={org} subject={whoami.subject} />
      ) : (
        <p role="status" className="text-sm text-text-muted">
          {isAuthDisabled()
            ? "Sign-in is off on this server. Connected accounts need it (LOOM_AUTH_REQUIRED=true)."
            : "Sign in with a personal account to manage connected accounts."}
        </p>
      )}
    </PageContainer>
  );
}

function OwnConnections({ org, subject }: { org: string; subject: string }) {
  const mounted = useMounted();
  const actions = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    actions.current = controller;
    return () => controller.abort();
  }, []);
  const current = () => {
    const s = useStore.getState();
    return (
      mounted.current &&
      s.authed &&
      !s.sessionExpired &&
      s.identity?.org === org &&
      s.whoami?.org === org &&
      s.whoami.subject === subject &&
      canCallOwnConnections(s.whoami)
    );
  };
  const [connections, setConnections] = useState<ConnectionEntry[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reading, setReading] = useState(true);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState<{ kind: ConnectionKind; disconnect: boolean } | null>(null);
  const busyRef = useRef(false);
  const navSeq = useStore((s) => s.navSeq);
  const asked = urlParam("kind");
  const selected = CONNECTION_KINDS.find((kind) => kind === asked);
  const providerList = useRef<HTMLUListElement>(null);
  const focusProvider = (kind: ConnectionKind) => {
    providerList.current?.querySelector<HTMLElement>(`#connection-${kind}`)?.focus();
  };
  useEffect(() => {
    if (selected && connections) focusProvider(selected);
  }, [selected, connections !== null, navSeq]);

  useAbortableEffect(
    async (signal, live) => {
      if (!current()) return;
      setReading(true);
      setError(null);
      try {
        const result = await listConnections(org, { signal });
        if (live() && current()) setConnections(result.connections);
      } catch (e) {
        if (live() && current()) setError(e);
      } finally {
        if (live() && current()) setReading(false);
      }
    },
    [org, subject, reload],
  );

  const act = async (entry: ConnectionEntry, disconnect: boolean) => {
    if (busyRef.current || reading || !current() || (!disconnect && entry.connect_available === false)) return;
    busyRef.current = true;
    setBusy({ kind: entry.kind, disconnect });
    try {
      if (disconnect) {
        const confirmed = await confirmAction({
          title: `Disconnect ${PROVIDER_LABELS[entry.kind]}?`,
          message: "This stops your document sources that use this connection and retires their imported copies.",
          confirmLabel: "Disconnect",
          danger: true,
        });
        if (!confirmed || !current()) return;
        const result = await disconnectConnection(org, entry.kind, { signal: actions.current?.signal });
        if (!current()) return;
        if (result.disconnected) {
          focusProvider(entry.kind);
          setConnections(
            (rows) =>
              rows?.map((row) =>
                row.kind === entry.kind
                  ? { ...row, connected: false, stored: false, account_email: null, scopes: [] }
                  : row,
              ) ?? null,
          );
          toast(`${PROVIDER_LABELS[entry.kind]} disconnected`, "ok");
        }
        setReload((n) => n + 1);
      } else {
        // The server replaces a stored connection on reconnect, usable or not, and retires the
        // sources that use it.
        if (entry.connected || entry.stored) {
          const confirmed = await confirmAction({
            title: `Reconnect ${PROVIDER_LABELS[entry.kind]}?`,
            message:
              "Reconnecting replaces this connection, stops the document sources that use it and retires their imported copies. Add them again afterwards.",
            confirmLabel: "Reconnect",
            danger: true,
          });
          if (!confirmed || !current()) return;
        }
        const result = await startConnection(entry.kind, { signal: actions.current?.signal });
        if (current()) goToConnectionConsent(result.authorization_url);
      }
    } catch (e) {
      if (current()) toastError(disconnect ? "Disconnect failed" : "Couldn't connect account", e);
    } finally {
      busyRef.current = false;
      if (current()) setBusy(null);
    }
  };

  return (
    <section aria-label="Your connected accounts" aria-busy={connections !== null && reading}>
      <div className="mb-3 flex justify-end">
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={reading}
          disabled={busy !== null}
          onClick={() => setReload((n) => n + 1)}
        >
          Refresh
        </BusyButton>
      </div>
      {!!error && (
        <ListState kind="error" things="connected accounts" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && connections === null && <Loading label="Loading connected accounts" />}
      {!error && connections !== null && (
        <ul ref={providerList} className="divide-y divide-border">
          {CONNECTION_KINDS.map((kind) => {
            const entry = connections.find((row) => row.kind === kind);
            const unavailable =
              entry?.connect_available === false
                ? `An operator must configure ${PROVIDER_LABELS[kind]} connections before you can connect your account.`
                : null;
            // A stored connection the server cannot use now is still the one a connect replaces.
            const kept = !!entry && (entry.connected || !!entry.stored);
            return (
              <li key={kind} className="flex flex-wrap items-center gap-3 py-4">
                <div className="min-w-0 flex-1 basis-40">
                  <SectionHeading id={`connection-${kind}`} label={PROVIDER_LABELS[kind]} level={2} focusable />
                  {entry?.connected && entry.account_email && (
                    <p className="m-0 break-all text-sm text-text-muted">{entry.account_email}</p>
                  )}
                  <Badge
                    text={
                      entry
                        ? entry.connected
                          ? "Connected"
                          : entry.stored
                            ? "Not usable"
                            : "Not connected"
                        : "Unavailable"
                    }
                    state={entry?.connected ? "success" : "neutral"}
                    size="sm"
                  />
                  {kept && !entry?.connected && (
                    <p className="m-0 mt-1 text-sm text-text-muted">
                      {unavailable
                        ? "This connection is stored but cannot be used now. You can disconnect it."
                        : "This connection is stored but cannot be used now. Reconnect to replace it, or disconnect it."}
                    </p>
                  )}
                  {unavailable && <p className="m-0 mt-1 text-sm text-text-muted">{unavailable}</p>}
                </div>
                {entry && (
                  <div className="flex flex-wrap gap-2">
                    <Unavailable reason={unavailable}>
                      <Button
                        type="secondary"
                        htmlType="button"
                        disabled={reading || busy !== null}
                        loading={busy?.kind === kind && !busy.disconnect}
                        aria-label={`${kept ? "Reconnect" : "Connect"} ${PROVIDER_LABELS[kind]}`}
                        onClick={() => void act(entry, false)}
                      >
                        {kept ? "Reconnect" : "Connect"}
                      </Button>
                    </Unavailable>
                    {kept && (
                      <Button
                        type="danger"
                        htmlType="button"
                        disabled={reading || busy !== null}
                        loading={busy?.kind === kind && busy.disconnect}
                        aria-label={`Disconnect ${PROVIDER_LABELS[kind]}`}
                        onClick={() => void act(entry, true)}
                      >
                        Disconnect
                      </Button>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
