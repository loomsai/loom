import { useId, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { getNamespace, reregisterNamespace, type NamespaceInfo } from "../api";
import { listInboxes, type Inbox } from "../api/tasks";
import { Loading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { holdsDirectRow, manageLine, unreadLine } from "../lib/callReason";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { canUpdateNamespace, restrictedReason } from "../lib/namespaceUpdate";
import { useStore } from "../lib/state";
import { useGrantRows } from "../lib/useGrantRows";

/** The most inboxes `inbox.list` answers: a list this long may be cut, so it says nothing
 *  about a name it does not hold. */
const LISTED = 200;

const WHO_SEES =
  "Everyone who reads this inbox sees how many reviews, proposals, reports and drafts wait, and which accounts should act.";
const NOT_POSTED = "Reminders are not posted: this inbox does not belong to the namespace.";
const NOT_KEPT = "The setting was not kept. Save again: a server one release behind drops it.";

/** What `namespace.get` answered: null while the read is out, the error of a failed read,
 *  or the row (null for a namespace the server does not find). */
type Stored = null | { error: unknown } | { info: NamespaceInfo | null };
/** What `inbox.list` answered: null while the read is out, "failed", or the inboxes the
 *  namespace owns. */
type Owned = null | "failed" | Inbox[];

const Muted = ({ children }: { children: ReactNode }) => <p className="m-0 text-xs text-text-muted">{children}</p>;

/**
 * The Stewardship tab's "Weekly reminder" line: the task inbox the namespace's weekly
 * reminder is posted to, a selector of the inboxes the namespace owns, Save and Turn off.
 * A save is one `namespace.register` that carries the row `namespace.get` answered just
 * before it with the one changed field, so no other setting is reset; the row is then read
 * again and the stored inbox shown. A caller who may not change the namespace's settings
 * sees the stored inbox, and the controls say what changing it needs.
 *
 * It reads `namespace.get` and `inbox.list` when the tab opens and after each save. A
 * server that does not serve the setting draws no line.
 */
export function NamespaceReminderInbox({ org, namespace }: { org: string; namespace: string }) {
  const whoami = useStore((s) => s.whoami);
  const navigate = useStore((s) => s.navigate);
  const grants = useGrantRows(org, true);
  const reasonId = useId();
  const [stored, setStored] = useState<Stored>(null);
  const [owned, setOwned] = useState<Owned>(null);
  const [settingReads, setSettingReads] = useState(0);
  const [inboxReads, setInboxReads] = useState(0);
  // The inbox picked and not saved yet; null shows the stored one.
  const [picked, setPicked] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const [dropped, setDropped] = useState(false);
  // The tab is mounted per (org, namespace), so an answer never lands under another scope.
  const scope = { org, namespace };

  useAbortableEffect(
    (signal, live) => {
      setStored(null);
      getNamespace(scope, { signal })
        .then((info) => live() && setStored({ info }))
        .catch((error: unknown) => live() && setStored({ error }));
    },
    [org, namespace, settingReads],
  );
  useAbortableEffect(
    (_signal, live) => {
      // A read after a save keeps the selector on screen; a retry of a failed read waits.
      setOwned((held) => (held === "failed" ? null : held));
      listInboxes(scope)
        .then((inboxes) => live() && setOwned(inboxes))
        .catch(() => live() && setOwned("failed"));
    },
    [org, namespace, inboxReads],
  );

  if (stored === null)
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span>Weekly reminder</span>
        <Loading layout="inline" label="Loading the reminder setting" />
      </div>
    );
  if ("error" in stored)
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span>The reminder setting could not be read.</span>
        <Button type="secondary" htmlType="button" onClick={() => setSettingReads((n) => n + 1)}>
          Retry
        </Button>
      </div>
    );
  const info = stored.info;
  // A namespace the server does not find, or a server that does not serve the setting.
  if (info?.reminder_inbox === undefined) return null;
  const inbox = info.reminder_inbox;

  // The rule of the namespace settings dialog, in its words.
  const rows = grants.rows;
  const reason = canUpdateNamespace(whoami, rows, scope, info)
    ? null
    : info.classification === "restricted"
      ? restrictedReason(grants, whoami, scope, { name: namespace, adminWord: "admin", what: "its settings" })
      : rows === null || !whoami
        ? unreadLine(grants.loading || !whoami, namespace)
        : manageLine(
            whoami,
            holdsDirectRow(rows, namespace),
            false,
            namespace,
            rows.find((r) => r.namespace === namespace)?.token_role,
          );

  const save = async (to: string) => {
    setSaving(true);
    setRefused(null);
    setDropped(false);
    try {
      // The row as it is stored now: every field a register would reset is sent back as read.
      const before = await getNamespace(scope);
      if (before) await reregisterNamespace(scope, before, { reminder_inbox: to });
      // The register went through: a read that fails now is a failed read, not a refused save.
      const after = await getNamespace(scope).then(
        (info) => ({ info }),
        (error: unknown) => ({ error }),
      );
      if ("error" in after) {
        setStored(after);
        return;
      }
      // A replica one release behind answers no field: the row on screen stays, and the
      // line says the save was not kept.
      if (!after.info || after.info.reminder_inbox !== undefined) setStored(after);
      const kept = after.info?.reminder_inbox === to;
      setDropped(!!before && !kept);
      // A pick the server kept is the stored inbox; one it dropped stays picked, to save again.
      setPicked(kept || to === "" ? null : to);
      setInboxReads((n) => n + 1);
    } catch (e) {
      setRefused(errorLine(e));
    } finally {
      // Until here both buttons are busy and ignore a press.
      setSaving(false);
    }
  };

  const names = owned === null || owned === "failed" ? [] : owned.map((i) => i.inbox);
  const whole = Array.isArray(owned) && owned.length < LISTED;
  const own = Array.isArray(owned) ? owned.find((i) => i.inbox === inbox) : undefined;
  const foreign = inbox !== "" && whole && !own;
  const selected = picked ?? inbox;
  const changed = selected !== "" && selected !== inbox;
  const options = [
    ...(inbox !== "" && Array.isArray(owned) && !own
      ? [{ value: inbox, label: foreign ? `${inbox} (not this namespace's)` : inbox }]
      : []),
    ...names.map((name) => ({ value: name, label: name })),
  ];

  return (
    <div className="space-y-1.5 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span>Weekly reminder: {inbox || "Off"}</span>
        {owned === null ? (
          <Loading layout="inline" label="Loading the namespace's inboxes" />
        ) : owned === "failed" ? (
          <>
            <span className="text-text-muted">The namespace's inboxes could not be read.</span>
            <Button type="secondary" htmlType="button" onClick={() => setInboxReads((n) => n + 1)}>
              Retry
            </Button>
          </>
        ) : owned.length === 0 ? (
          <>
            <span className="text-text-muted">This namespace owns no inbox.</span>
            <Link component="button" type="button" size="sm" onClick={() => navigate("tasks")}>
              Register an inbox on the Tasks page
            </Link>
          </>
        ) : (
          <>
            <div className="min-w-48">
              <Select
                value={selected}
                placeholder="Choose an inbox"
                disabled={!!reason || saving}
                triggerProps={{ "aria-label": "Reminder inbox", "aria-describedby": reason ? reasonId : undefined }}
                onSelect={setPicked}
                options={options}
              />
            </div>
            <Unavailable reason={reason}>
              <BusyButton
                type="secondary"
                htmlType="button"
                busy={saving}
                disabled={!reason && !changed}
                onClick={() => void save(selected)}
              >
                Save
              </BusyButton>
            </Unavailable>
          </>
        )}
        {inbox !== "" && (
          <Unavailable reason={reason}>
            <BusyButton type="secondary" htmlType="button" busy={saving} onClick={() => void save("")}>
              Turn off
            </BusyButton>
          </Unavailable>
        )}
      </div>
      <Muted>{WHO_SEES}</Muted>
      {reason && (
        <p id={reasonId} className="m-0 text-xs text-text-muted">
          {reason}
        </p>
      )}
      {foreign && <Muted>{NOT_POSTED}</Muted>}
      {own && own.webhook_url === "" && <Muted>The reminder shows on the Tasks page and the bell only.</Muted>}
      {dropped && (
        <p role="status" className="m-0 text-xs text-text-muted">
          {NOT_KEPT}
        </p>
      )}
      {refused && (
        <p role="alert" className="m-0 text-xs text-danger">
          {refused}
        </p>
      )}
    </div>
  );
}
