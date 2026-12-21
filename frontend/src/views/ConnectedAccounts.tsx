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
import { aliasConfirmTicket, listMyAliases, type AliasOrigin, type PersonAlias } from "../api/aliases";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { Loading, PageHeader } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { SectionHeading } from "../components/ui/SectionHeading";
import { Unavailable } from "../components/ui/Unavailable";
import { PageContainer } from "../layout/PageContainer";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { goToAliasProof } from "../lib/aliasProof";
import { isOpAbsent } from "../lib/opAbsent";
import { goToConnectionConsent } from "../lib/navigation";
import { urlParam, useStore } from "../lib/state";
import { PROVIDER_LABELS } from "../lib/connections";
import { canCallOwnConnections, isOwnPerson } from "../lib/ownConnections";
import { isAuthDisabled } from "../api";

export function ConnectedAccounts() {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org ?? "");
  const authed = useStore((s) => s.authed);
  const expired = useStore((s) => s.sessionExpired);
  const setView = useStore((s) => s.setView);
  const person = authed && !expired && isOwnPerson(whoami) && whoami?.org === org;
  const available = person && canCallOwnConnections(whoami);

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
      {person && whoami?.subject && (
        <OwnAliases key={JSON.stringify(["aliases", org, whoami.subject])} org={org} subject={whoami.subject} />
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

const ORIGIN_LABELS: Record<AliasOrigin, string> = {
  directory: "from your directory",
  admin: "entered by an admin",
};

/** The caller's own email aliases. A pending one admits nothing until the person confirms it
 *  by signing in with it at the identity provider: Confirm asks for a ticket and posts it to
 *  the server's proof page, which leaves for the provider. */
function OwnAliases({ org, subject }: { org: string; subject: string }) {
  const [aliases, setAliases] = useState<PersonAlias[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      setError(null);
      try {
        const result = await listMyAliases({ signal });
        if (live()) setAliases(result.aliases);
      } catch (e) {
        if (!live()) return;
        // A replica a release behind serves no alias list, and no alias is written until
        // every replica reads them: the person holds none yet.
        if (isOpAbsent(e)) setAliases([]);
        else setError(e);
      }
    },
    [org, subject, reload],
  );

  const confirm = async (alias: PersonAlias) => {
    if (busy !== null) return;
    setBusy(alias.alias_id);
    try {
      const { ticket } = await aliasConfirmTicket(org, alias.alias_id);
      goToAliasProof(ticket);
    } catch (e) {
      toastError("Couldn't start the confirmation", e);
      setBusy(null);
    }
  };

  return (
    <section aria-labelledby="email-aliases" className="mt-8">
      <SectionHeading id="email-aliases" label="Your email aliases" level={2} />
      <p className="max-w-2xl text-sm text-text-muted mb-3">
        Other addresses of yours that an admin or your directory added. Once you confirm one, a document shared with
        that address is shared with you.
      </p>
      {!!error && (
        <ListState kind="error" things="email aliases" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && aliases === null && <Loading label="Loading email aliases" />}
      {!error && aliases?.length === 0 && <p className="text-sm text-text-muted">You have no email aliases.</p>}
      {!error && !!aliases?.length && (
        <ul className="divide-y divide-border">
          {aliases.map((alias) => (
            <li key={alias.alias_id} className="flex flex-wrap items-center gap-3 py-3">
              <div className="min-w-0 flex-1 basis-40">
                <p className="m-0 break-all text-sm">{alias.address}</p>
                <Badge
                  text={alias.state === "verified" ? "Confirmed" : "Waiting for you to confirm"}
                  state={alias.state === "verified" ? "success" : "neutral"}
                  size="sm"
                />
                <p className="m-0 mt-1 text-sm text-text-muted">{ORIGIN_LABELS[alias.origin]}</p>
              </div>
              {alias.state === "pending" && (
                <div className="flex flex-col items-end gap-1">
                  <Button
                    type="secondary"
                    htmlType="button"
                    disabled={busy !== null}
                    loading={busy === alias.alias_id}
                    aria-label={`Confirm ${alias.address}`}
                    onClick={() => void confirm(alias)}
                  >
                    Confirm
                  </Button>
                  <p className="m-0 text-sm text-text-muted">Sign in with this address as its own account</p>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
