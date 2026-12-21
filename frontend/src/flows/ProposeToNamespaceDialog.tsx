import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import {
  getNamespace,
  proposeMemoryTo,
  type Identity,
  type MemoryDetail,
  type MyNamespaceEntry,
  type WhoAmI,
} from "../api";
import { callReason } from "../lib/callReason";
import { humanizeError, toastCommitted } from "../lib/errorWords";
import { ApiError, isPublicationPending } from "../lib/errors";
import { isCollectionName } from "../lib/namespace";
import { roleOnNamespace, useNamespaceRoleRead, type NamespaceRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { toast, type ToastAction } from "../components/Toast";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert } from "../components/ui";

interface Props {
  onClose: () => void;
  /** Where the memory is read: its org and namespace. */
  source: Identity;
  memoryKey: string;
  /** The row as the drawer read it: its value and fields go into the proposal. */
  row: MemoryDetail;
}

/** The namespaces a memory of `source` may be proposed or copied to, each with the caller's
 *  role there: another memory namespace the caller may write (`callReason`), not a request to
 *  join. A repository, a tracker and a collection take no memory from another namespace. */
export function memoryTargets(
  rows: MyNamespaceEntry[],
  whoami: WhoAmI | null,
  source: string,
): { namespace: string; role: NamespaceRole }[] {
  return rows.flatMap((r) => {
    const role = roleOnNamespace(whoami, rows, r.namespace);
    const offered =
      role !== null &&
      r.namespace !== source &&
      r.status !== "pending" &&
      (r.kind ?? "memory") === "memory" &&
      !isCollectionName(r.namespace) &&
      callReason("memory.set", { role, loading: false, rows }, whoami, r.namespace) === null;
    return offered ? [{ namespace: r.namespace, role }] : [];
  });
}

const waits = (namespace: string) =>
  `Proposed to ${namespace}: it waits for an administrator of ${namespace} to accept it, and is not recalled until then.`;

/** The proposal's review, in its namespace, which the page switches to for the visit. */
function openProposals(namespace: string, key: string): ToastAction {
  return {
    label: "Open proposals",
    run: () => {
      const s = useStore.getState();
      if (s.identity && s.identity.namespace !== namespace) s.setIdentity({ ...s.identity, namespace });
      s.navigate("admin:review_queue", { query: { tab: "proposals", key } });
    },
  };
}

/** A refusal of the key in the dialog's words, since the server's words name request fields
 *  and ops. `PRECONDITION_FAILED` answers the `absent` the proposal sends: the key's
 *  namespace-wide row there is not deleted, and the accepted ones answered `KEY_HOLDS_FACT`
 *  first. `PINNED_CONFLICT` is a pinned row under the key or a pinned memory the value
 *  contradicts; `LOCKED` a lock on the key's row, which a namespace admin lifts. */
function refusalLine(e: unknown, namespace: string, key: string): string {
  if (!(e instanceof ApiError)) return humanizeError(e);
  if (e.code === "KEY_HOLDS_FACT")
    return `${namespace} already holds an accepted memory under ${key}, and a proposal cannot replace it. Edit that memory in ${namespace} instead.`;
  if (e.code === "PRECONDITION_FAILED")
    return `${namespace} already holds a memory under ${key} that is not live: a proposal, a rejected one or a retired one. Open ${key} in ${namespace} to see which.`;
  if (e.code === "PINNED_CONFLICT")
    return `${namespace} holds a pinned memory this proposal would replace, and a proposal never replaces a pinned memory. Edit that memory in ${namespace} instead, or unpin it there first.`;
  if (e.code === "LOCKED") {
    const by = typeof e.detail.locked_by === "string" && e.detail.locked_by ? ` by ${e.detail.locked_by}` : "";
    return `${key} is locked in ${namespace}${by}, and a proposal cannot change it. An administrator of ${namespace} can unlock it; then propose again.`;
  }
  return humanizeError(e);
}

export function ProposeToNamespaceDialog({ onClose, source, memoryKey, row }: Props) {
  const whoami = useStore((s) => s.whoami);
  const { rows, loading } = useNamespaceRoleRead(source.namespace);
  const targets = rows ? memoryTargets(rows, whoami, source.namespace) : [];
  const [target, setTarget] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const onSubmit = async () => {
    if (target === "" || busy) return;
    setBusy(true);
    setError(null);
    try {
      // A restricted namespace reads as missing to whoever holds no grant on it, so the
      // proposal names its source only when the source reads as standard.
      const from = await getNamespace(source).catch(() => null);
      const named = from?.classification === "standard" ? source.namespace : null;
      const r = await proposeMemoryTo(source.org, named, target, memoryKey, row);
      // A namespace that already holds the fact absorbs the write as a restatement.
      if (r.status === "proposed") toast(waits(target), "ok", { action: openProposals(target, memoryKey) });
      else toast(`${target} already holds this memory: nothing waits for review.`, "info");
    } catch (e) {
      // Stored, with only the lists behind: the dialog closes as after a success.
      if (!isPublicationPending(e)) {
        setError(refusalLine(e, target, memoryKey));
        setBusy(false);
        return;
      }
      toastCommitted(e, waits(target), { action: openProposals(target, memoryKey) });
    }
    onClose();
  };

  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title="Propose to namespace"
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Proposes <span className="font-mono text-text">{memoryKey}</span> from{" "}
            <span className="font-mono text-text">{source.namespace}</span> to another namespace, under the same key. An
            administrator of that namespace accepts or rejects it in its Review queue; until it is accepted, no agent
            there recalls it. The original stays where it is.
          </p>
          <Select
            id="propose-target-namespace"
            label="Destination namespace (you can write to)"
            value={target || undefined}
            onSelect={setTarget}
            disabled={rows === null}
            placeholder={
              loading
                ? "Loading namespaces"
                : rows === null
                  ? "Couldn't load your namespaces"
                  : targets.length === 0
                    ? "No other namespace you can write to"
                    : "Select a namespace…"
            }
          >
            {targets.map((t) => (
              <Select.Item key={t.namespace} value={t.namespace}>
                {t.namespace} · {t.role}
              </Select.Item>
            ))}
          </Select>
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={target === "" || busy} loading={busy}>
            Propose memory
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
