import { useRef, useState, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  createOrg,
  deleteOrg,
  getOrg,
  listOrgs,
  orgNameRefusal,
  updateOrg,
  withoutClaim,
  type Org,
  type OrgChange,
  type OrgClaimed,
  type OrgFilters,
  type OrgPage,
  type OrgOrigin,
  type OrgState,
} from "../../api/orgs";
import { useStore } from "../../lib/state";
import { canAdministerOrgs } from "../../lib/role";
import { openOrg } from "../../lib/openedOrg";
import { useAbortableEffect, useVisiblePoll } from "../../lib/hooks";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { humanizeError } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { parseChTime } from "../../lib/chTime";
import { listTimeTitle } from "../../lib/format";
import { CopyButton } from "../../components/CopyButton";
import { EmptyState } from "../../components/EmptyState";
import { ListState } from "../../components/ui/ListState";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu, type RowMenuItem } from "../../components/ui/RowMenu";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { fieldError } from "../../components/ui/fieldError";
import { TableSkeleton } from "../../components/Skeleton";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError, toastErrorLine } from "../../components/Toast";
import { Alert, PageHeader } from "../../components/ui";
import { PageContainer } from "../../layout/PageContainer";
import { LimitDialog, LimitsCell, NO_COUNTED_LIMITS, useOrgLimits } from "./OrgLimits";

const STATE_BADGE: Record<string, BadgeState> = {
  active: "success",
  suspended: "warning",
  deleting: "danger",
  deleted: "neutral",
};
const STATES: Record<OrgState, string> = {
  active: "Active",
  suspended: "Suspended",
  deleting: "Deleting",
  deleted: "Deleted",
};
const ORIGINS: Record<OrgOrigin, string> = {
  admin: "Platform admin",
  self_service: "Sign-up",
  backfill: "Backfill",
  config: "Configuration",
};
const ALL = "all";
// The start of a row menu's name (`ui/RowMenu`), which the last page's focus looks for.
const MENU = "Actions for ";
// How often an org this page deleted is read again until its rows are erased.
const POLL_MS = 15_000;

/** A row changed since it was read: org.update answers 409 PRECONDITION_FAILED with reason
 *  "version". Its other reason here, "state", refuses a deleting or deleted org, which the
 *  server's words say. */
function staleVersion(e: unknown): boolean {
  return e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "version";
}

function claimWords(o: Org): ReactNode {
  // The directory keeps a claim's expiry once it passes: only a redeem or the org's
  // deletion clears it.
  const expires = parseChTime(o.owner_claim_expires_at);
  if (expires) {
    return (
      <>
        {expires.getTime() > Date.now() ? "Open until" : "Expired"} <ListTime time={o.owner_claim_expires_at} quiet />
      </>
    );
  }
  if (o.claimed_at) {
    return (
      <>
        Claimed <ListTime time={o.claimed_at} quiet />
      </>
    );
  }
  // A deleted org whose last claim nobody redeemed.
  return o.owner_claim_version > 0 ? "Not redeemed" : "None issued";
}

/** org.list answers 503 ORG_REGISTRY_UNAVAILABLE where no org directory serves: a Postgres
 *  deployment with no router, and a router cell that is not the first. Only a configuration
 *  change ends it. */
function noDirectory(e: unknown): boolean {
  return e instanceof ApiError && e.code === "ORG_REGISTRY_UNAVAILABLE";
}

/**
 * A platform admin's org directory: every org of the deployment, with a router or without
 * one. An org is created here; changed at its row's version (its display name edited, a new
 * owner claim, a suspension or a reactivation); and deleted once suspended. The org ops
 * need auth on, so only a platform admin on such a server sees the page and its entry.
 */
export function Orgs() {
  const whoami = useStore((s) => s.whoami);
  const shownOrg = useStore((s) => s.identity?.org);
  const allowed = canAdministerOrgs(whoami);
  const [state, setState] = useState<OrgState | "">("");
  const [origin, setOrigin] = useState<OrgOrigin | "">("");
  // The orgs read and the cursor of the page after them.
  const [list, setList] = useState<OrgPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [dialog, setDialog] = useState<"create" | { displayName: Org } | { remove: Org } | { limit: Org } | null>(null);
  // The name the create dialog opens with: an org in use that Register names.
  const [preset, setPreset] = useState("");
  // The one-time owner claim the server just answered: shown in its dialog, kept nowhere else.
  const [claim, setClaim] = useState<{ org: OrgClaimed; reissued: boolean } | null>(null);
  // The orgs this page deleted, read again until they are deleted.
  const [watching, setWatching] = useState<string[]>([]);
  // Each listed org's limits and usage, read a page of orgs at a time.
  const { limits, read: readLimits } = useOrgLimits();
  const shownLimits = limits !== null && limits !== "hidden" ? limits : null;
  const filters: OrgFilters = { ...(state && { state }), ...(origin && { origin }) };
  const reload = () => setReads((n) => n + 1);
  // Moves with every first-page read, so a Load more answer for the list it replaced is dropped.
  const generation = useRef(0);
  const rows = list?.orgs ?? null;
  const cursor = list?.next_cursor ?? "";
  const unregistered = list?.unregistered ?? [];
  const create = (name = "") => {
    setPreset(name);
    setDialog("create");
  };
  const tableBox = useRef<HTMLDivElement | null>(null);
  // The last page removes Load more, which held the focus: the menu of the first row it
  // added takes it. A deleting or deleted row has no menu.
  const markShown = useLastPageFocus({
    loading: loadingMore,
    more: cursor !== "",
    rows: () =>
      [...(tableBox.current?.querySelectorAll<HTMLElement>(`button[aria-label^="${MENU}"]`) ?? [])].map((el) => [
        el.getAttribute("aria-label")?.slice(MENU.length) ?? "",
        el,
      ]),
    fallback: () => tableBox.current,
  });

  useAbortableEffect(
    (signal, live) => {
      if (!allowed) return;
      generation.current += 1;
      setRefreshing(true);
      listOrgs(filters, "", signal)
        .then((page) => {
          if (!live()) return;
          setList(page);
          setError(null);
          readLimits(
            page.orgs.map((o) => o.name),
            signal,
          );
        })
        .catch((e) => live() && setError(e))
        .finally(() => live() && setRefreshing(false));
    },
    [allowed, state, origin, reads],
  );

  // A row the server answered, put in place of the one listed, without its claim.
  const put = (org: Org) =>
    setList((cur) => cur && { ...cur, orgs: cur.orgs.map((r) => (r.name === org.name ? withoutClaim(org) : r)) });
  const reread = async (name: string): Promise<Org | null> => {
    try {
      const org = await getOrg(name);
      put(org);
      return org;
    } catch {
      reload();
      return null;
    }
  };

  useVisiblePoll(
    () => {
      for (const name of watching) {
        getOrg(name)
          .then((org) => {
            put(org);
            if (org.state !== "deleting") setWatching((w) => w.filter((n) => n !== name));
          })
          .catch(() => {
            /* read again at the next tick */
          });
      }
    },
    POLL_MS,
    watching.length > 0,
  );

  if (!allowed) {
    return (
      <PageContainer>
        <EmptyState
          icon="secure"
          title="Platform admins only"
          description="The org directory lists and changes every org on this deployment, so only a platform admin token on a deployment that requires sign-in may open it."
        />
      </PageContainer>
    );
  }

  if (noDirectory(error)) {
    return (
      <PageContainer>
        <div className="mb-6">
          <PageHeader title="Orgs" />
        </div>
        <EmptyState
          icon="building"
          title="No org directory here"
          description="Under the Postgres storage authority the org ops run on the first cell of a router. A deployment with no router has no org directory, and any other cell refuses them: open this page on the first cell."
        />
      </PageContainer>
    );
  }

  const loadMore = () => {
    const at = generation.current;
    markShown((rows ?? []).map((o) => o.name));
    setLoadingMore(true);
    listOrgs(filters, cursor)
      .then((page) => {
        // Added only to the read the cursor came from: a refresh or a filter replaced it.
        setList((cur) =>
          cur && generation.current === at && cur.next_cursor === cursor
            ? { ...cur, orgs: [...cur.orgs, ...page.orgs], next_cursor: page.next_cursor }
            : cur,
        );
        readLimits(page.orgs.map((o) => o.name));
      })
      .catch((e) => toastError("Loading more orgs failed", e, { read: true }))
      .finally(() => setLoadingMore(false));
  };

  // One change at the row's version. A stale version reads the row again and says so.
  const change = async (org: Org, what: OrgChange, failed: string): Promise<OrgClaimed | null> => {
    try {
      const answer = await updateOrg(org, what);
      put(answer);
      return answer;
    } catch (e) {
      if (staleVersion(e)) {
        await reread(org.name);
        toastErrorLine(`${org.name} changed since it was read, and now shows as it is. Check it and try again.`, e);
      } else {
        toastError(failed, e);
      }
      return null;
    }
  };
  const suspend = async (org: Org) => {
    const ok = await confirmAction({
      title: `Suspend ${org.name}?`,
      message: "Every call, worker pass and sign-in in the org is refused until it is reactivated. Nothing is deleted.",
      confirmLabel: "Suspend",
      danger: true,
    });
    if (ok && (await change(org, { state: "suspended" }, "Suspend failed"))) toast(`Suspended ${org.name}`, "ok");
  };
  const reactivate = async (org: Org) => {
    const ok = await confirmAction({
      title: `Reactivate ${org.name}?`,
      message: "The org serves again: its calls, workers and sign-ins resume.",
      confirmLabel: "Reactivate",
    });
    if (ok && (await change(org, { state: "active" }, "Reactivate failed"))) toast(`Reactivated ${org.name}`, "ok");
  };
  const reissue = async (org: Org) => {
    const ok = await confirmAction({
      title: `Issue a new owner claim for ${org.name}?`,
      message: org.claimed_at
        ? "The org is claimed, so whoever redeems the new claim becomes one more org admin. It replaces any claim not yet redeemed."
        : "It replaces any claim not yet redeemed.",
      confirmLabel: "Issue claim",
    });
    if (!ok) return;
    const answer = await change(org, { reissue_owner_claim: true }, "Issuing a claim failed");
    if (answer?.owner_claim) setClaim({ org: answer, reissued: true });
  };

  const someCell = (rows ?? []).some((r) => r.cell);
  const filtered = state !== "" || origin !== "";
  const own = whoami?.org;
  let body: ReactNode;
  if (error && rows === null) {
    body = <ListState kind="error" things="orgs" error={error} onRetry={reload} />;
  } else if (rows !== null && rows.length === 0 && filtered) {
    body = (
      <ListState
        kind="filtered"
        things="orgs"
        onClear={() => {
          setState("");
          setOrigin("");
        }}
      />
    );
  } else if (rows !== null && rows.length === 0) {
    body = (
      <ListState
        kind="empty"
        icon="building"
        title="No orgs yet"
        description="An org is listed here once someone signs up for one, the deployment's configuration names it, or a platform admin creates it."
        action={{ label: "Create org", onClick: () => create() }}
      />
    );
  } else {
    body = (
      <div ref={tableBox} tabIndex={-1} className="outline-none">
        <Table
          aria-label="Orgs"
          aria-busy={rows === null || refreshing || undefined}
          noDataMessage={rows === null ? <TableSkeleton label="Loading orgs" /> : undefined}
          size="sm"
          headers={[
            { label: "Name" },
            { label: "Display name" },
            { label: "State", width: "110px" },
            { label: "Origin", width: "130px" },
            ...(someCell ? [{ label: "Cell", width: "110px" }] : []),
            ...(shownLimits ? [{ label: "Limits", width: "260px" }] : []),
            { label: "Owner claim", width: "170px" },
            { label: <span className="sr-only">Actions</span>, width: "56px" },
          ]}
          rows={(rows ?? []).map((o) => {
            const actions: RowMenuItem[] = [];
            // The dashboard's pages read and change the org it shows: this one, after the pick.
            if (o.state === "active" && o.name !== shownOrg)
              actions.push({
                label: "Open in dashboard",
                icon: "arrow-right",
                onSelect: () => openOrg(o.name === own ? null : o.name),
              });
            if (o.state === "active" || o.state === "suspended") {
              actions.push(
                { label: "Edit display name", icon: "pencil", onSelect: () => setDialog({ displayName: o }) },
                { label: "Issue owner claim", icon: "key", onSelect: () => void reissue(o) },
              );
              if (shownLimits?.orgs[o.name])
                actions.push({ label: "Set limit…", icon: "disk", onSelect: () => setDialog({ limit: o }) });
            }
            if (o.state === "active") {
              actions.push({
                label: "Suspend",
                icon: "pause",
                danger: true,
                // The server refuses it: the token's own calls would be refused, the
                // reactivation too.
                reason: o.name === own ? "Your token acts in this org; suspend it with a token of another org." : null,
                onSelect: () => void suspend(o),
              });
            }
            if (o.state === "suspended") {
              actions.push(
                { label: "Reactivate", icon: "play", onSelect: () => void reactivate(o) },
                { label: "Delete", icon: "trash", danger: true, onSelect: () => setDialog({ remove: o }) },
              );
            }
            return {
              id: o.name,
              items: [
                { label: <span className="font-mono text-xs">{o.name}</span> },
                { label: o.display_name || "—" },
                { label: <Badge text={o.state} state={STATE_BADGE[o.state] ?? "neutral"} size="sm" /> },
                { label: ORIGINS[o.origin as OrgOrigin] ?? o.origin },
                ...(someCell ? [{ label: o.cell ? <span className="font-mono text-xs">{o.cell}</span> : "—" }] : []),
                ...(shownLimits
                  ? [{ label: <LimitsCell units={shownLimits.orgs[o.name]} nearRatio={shownLimits.nearRatio} /> }]
                  : []),
                { label: claimWords(o) },
                { label: actions.length > 0 ? <RowMenu name={o.name} items={actions} /> : null },
              ],
            };
          })}
        />
        {cursor && (
          <div className="mt-4 flex justify-center">
            <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={loadMore}>
              Load more
            </BusyButton>
          </div>
        )}
      </div>
    );
  }

  const count =
    rows !== null && rows.length > 0
      ? `${rows.length.toLocaleString()} ${rows.length === 1 ? "org" : "orgs"}${cursor ? ", more to load" : ""}`
      : undefined;
  const empty = rows !== null && rows.length === 0 && !filtered && !error;

  return (
    <PageContainer>
      <div className="mb-6">
        <PageHeader
          title="Orgs"
          description="The orgs in this deployment's directory: create or register one, suspend or reactivate it, give it a new owner claim, or delete a suspended one."
          actions={
            <span className="inline-flex gap-2">
              <BusyButton type="secondary" htmlType="button" iconLeft="refresh" onClick={reload} busy={refreshing}>
                Refresh
              </BusyButton>
              {!empty && (
                <Button type="primary" htmlType="button" onClick={() => create()}>
                  Create org
                </Button>
              )}
            </span>
          }
        />
      </div>
      <ListToolbar label="Filters and count" search={false} count={count}>
        <Select
          value={state || ALL}
          onSelect={(v) => setState(v === ALL ? "" : (v as OrgState))}
          triggerProps={{ "aria-label": "Filter orgs by state" }}
          className="w-40 shrink-0"
        >
          <Select.Item value={ALL}>Every state</Select.Item>
          {Object.entries(STATES).map(([value, label]) => (
            <Select.Item key={value} value={value}>
              {label}
            </Select.Item>
          ))}
        </Select>
        <Select
          value={origin || ALL}
          onSelect={(v) => setOrigin(v === ALL ? "" : (v as OrgOrigin))}
          triggerProps={{ "aria-label": "Filter orgs by origin" }}
          className="w-44 shrink-0"
        >
          <Select.Item value={ALL}>Every origin</Select.Item>
          {Object.entries(ORIGINS).map(([value, label]) => (
            <Select.Item key={value} value={value}>
              {label}
            </Select.Item>
          ))}
        </Select>
      </ListToolbar>
      {!!error && rows !== null && <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />}
      {unregistered.length > 0 && (
        <div className="mb-4">
          <Alert
            state="info"
            title={`${unregistered.length.toLocaleString()} ${unregistered.length === 1 ? "org holds" : "orgs hold"} data with no directory row`}
            text={
              <div className="space-y-2">
                <p>
                  An org serves as the claim its tokens carry until it is registered. Registering one issues its owner
                  claim: whoever redeems it becomes its org admin.
                </p>
                <div className="flex flex-wrap gap-2">
                  {unregistered.map((name) => (
                    <Button key={name} type="secondary" htmlType="button" onClick={() => create(name)}>
                      Register {name}
                    </Button>
                  ))}
                </div>
              </div>
            }
          />
        </div>
      )}
      {shownLimits?.authority === "clickhouse" && <p className="mb-2 text-sm text-text-muted">{NO_COUNTED_LIMITS}</p>}
      {body}
      {dialog !== null && dialog !== "create" && "limit" in dialog && shownLimits?.orgs[dialog.limit.name] && (
        <LimitDialog
          org={dialog.limit.name}
          units={shownLimits.orgs[dialog.limit.name]}
          onClose={() => setDialog(null)}
          onSaved={(message) => {
            setDialog(null);
            toast(message, "ok");
            readLimits([dialog.limit.name]);
          }}
        />
      )}
      {dialog === "create" && (
        <CreateDialog
          preset={preset}
          inUse={unregistered}
          onClose={() => setDialog(null)}
          onCreated={(org) => {
            setDialog(null);
            reload();
            if (org.owner_claim) setClaim({ org, reissued: false });
            // A resent create answers the org it made, with no claim once that one is spent.
            else
              toast(
                `${org.name} was created before; issue a new owner claim from its row if its owner needs one`,
                "ok",
              );
          }}
        />
      )}
      {dialog !== null && dialog !== "create" && "displayName" in dialog && (
        <DisplayNameDialog
          org={dialog.displayName}
          reread={reread}
          onClose={() => setDialog(null)}
          onSaved={(org) => {
            setDialog(null);
            put(org);
            toast(`Saved the display name of ${org.name}`, "ok");
          }}
        />
      )}
      {dialog !== null && dialog !== "create" && "remove" in dialog && (
        <DeleteDialog
          org={dialog.remove}
          onClose={() => setDialog(null)}
          onDeleted={(org) => {
            setDialog(null);
            put(org);
            if (org.state === "deleting") setWatching((w) => [...w.filter((n) => n !== org.name), org.name]);
            toast(`Deleting ${org.name}: its rows are being erased`, "ok");
          }}
        />
      )}
      {claim && <ClaimDialog claim={claim.org} reissued={claim.reissued} onClose={() => setClaim(null)} />}
    </PageContainer>
  );
}

function CreateDialog({
  preset,
  inUse,
  onClose,
  onCreated,
}: {
  preset: string;
  inUse: string[];
  onClose: () => void;
  onCreated: (org: OrgClaimed) => void;
}) {
  const [name, setName] = useState(preset);
  const [displayName, setDisplayName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refusal = name ? orgNameRefusal(name) : null;
  const submit = async () => {
    if (!name || refusal) return;
    setBusy(true);
    setError(null);
    try {
      onCreated(await createOrg(name, displayName.trim()));
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(v) => !v && !busy && onClose()} title="Create org" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            The org is active at once. Its owner becomes its first org admin with the one-time claim shown next.
          </p>
          <TextField
            id="org-create-name"
            label="Name (lowercase letters, digits and hyphens)"
            value={name}
            onChange={setName}
            maxLength={63}
            {...fieldError("org-create-name-error", refusal)}
          />
          <TextField
            id="org-create-display"
            label="Display name (optional)"
            value={displayName}
            onChange={setDisplayName}
            maxLength={200}
          />
          {inUse.includes(name) && (
            <Alert
              state="warning"
              text={`${name} already holds data. Creating it registers that org with its data, and whoever redeems the owner claim becomes its org admin.`}
            />
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !name || !!refusal} loading={busy}>
            Create
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function DisplayNameDialog({
  org,
  reread,
  onSaved,
  onClose,
}: {
  org: Org;
  reread: (name: string) => Promise<Org | null>;
  onSaved: (org: Org) => void;
  onClose: () => void;
}) {
  // The row the save names the version of: read again when it changed meanwhile.
  const [row, setRow] = useState(org);
  const [displayName, setDisplayName] = useState(org.display_name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const shown = displayName.trim();
  const submit = async () => {
    if (!shown || shown === row.display_name) return;
    setBusy(true);
    setError(null);
    try {
      onSaved(await updateOrg(row, { display_name: shown }));
    } catch (e) {
      if (staleVersion(e)) {
        const fresh = await reread(row.name);
        // Someone saved the same name meanwhile: nothing is left to save.
        if (fresh?.display_name === shown) {
          onSaved(fresh);
          return;
        }
        if (fresh) setRow(fresh);
        setError(
          fresh
            ? `${row.name} changed since it was read; its display name is now "${fresh.display_name}". Save again to apply yours.`
            : `${row.name} changed since it was read. Close this and open it again from the list.`,
        );
      } else {
        setError(humanizeError(e));
      }
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Display name of ${org.name}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <TextField
            id="org-display-name"
            label="Display name"
            value={displayName}
            onChange={setDisplayName}
            maxLength={200}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="primary"
            htmlType="submit"
            disabled={busy || !shown || shown === row.display_name}
            loading={busy}
          >
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function DeleteDialog({ org, onClose, onDeleted }: { org: Org; onClose: () => void; onDeleted: (org: Org) => void }) {
  const [typed, setTyped] = useState("");
  const [now, setNow] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === org.name && (!now || reason.trim() !== "") && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      onDeleted(await deleteOrg(org.name, now, reason.trim()));
    } catch (e) {
      const from = e instanceof ApiError && e.code === "ORG_DELETE_GRACE" ? String(e.detail.deletable_at ?? "") : "";
      setError(
        from
          ? `${org.name} was suspended less than the deployment's grace ago. Delete it after ${listTimeTitle(from)}, or now with "Delete now" and a reason.`
          : humanizeError(e),
      );
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Delete ${org.name}`}
      className="w-full max-w-[560px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Every row of the org is erased: its memories, documents, code indexes, accounts and grants. The deletion
            cannot be undone, and the org's name is never given to another org. The audit trail is kept.
          </p>
          <TextField id="org-delete-confirm" label={`Type ${org.name} to confirm`} value={typed} onChange={setTyped} />
          <Checkbox
            label="Delete now, before the grace after its suspension ends"
            checked={now}
            onCheckedChange={(x) => setNow(x === true)}
          />
          <TextAreaField
            id="org-delete-reason"
            label={now ? "Reason (kept in the audit log)" : "Reason (optional, kept in the audit log)"}
            value={reason}
            onChange={setReason}
            rows={2}
            maxLength={500}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            Delete org
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** The one-time owner claim: shown while this dialog is open and kept nowhere, so closing
 *  it is the last time the page has it. A claim issued again may go to an org that already
 *  has org admins, so its redeemer is not said to be the first. */
function ClaimDialog({ claim, reissued, onClose }: { claim: OrgClaimed; reissued: boolean; onClose: () => void }) {
  // With no router and no LOOM_PUBLIC_BASE_URL the server answers the path alone, which is
  // this dashboard's own server.
  const page = new URL(claim.claim_url, window.location.origin).href;
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Owner claim for ${claim.name}`}
      className="w-full max-w-[600px]"
    >
      <div className="space-y-4">
        <Alert
          state="warning"
          text={
            <>
              <strong>Shown once.</strong> Copy the claim now; closing this dialog leaves no copy of it here.
            </>
          }
        />
        <p className="text-sm text-text-muted leading-relaxed">
          Send it to the org's owner privately. They open the claim page, enter the org and the claim, and become
          {reissued ? " an org admin" : " its first org admin"}
          {claim.owner_claim_expires_at && (
            <>
              {" "}
              before it expires <ListTime time={claim.owner_claim_expires_at} />
            </>
          )}
          .
        </p>
        <code className="block break-all rounded-lg bg-surface-2 p-3 font-mono text-xs">{claim.owner_claim}</code>
        <CopyButton text={claim.owner_claim} label="Copy claim" ariaLabel="Copy the owner claim" />
        <p className="text-sm">
          Claim page: <span className="font-mono text-xs break-all">{page}</span>
        </p>
      </div>
      <ModalFooter>
        <Button type="primary" htmlType="button" onClick={onClose}>
          Done
        </Button>
      </ModalFooter>
    </Modal>
  );
}
