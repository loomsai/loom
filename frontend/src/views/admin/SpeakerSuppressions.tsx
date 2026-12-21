import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  SUPPRESSION_RETURNS,
  keptOutText,
  listSuppressions,
  personText,
  removeSuppression,
  type SuppressionEntry,
} from "../../api/speakerErasure";
import { useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { utcDate } from "../../lib/format";
import { humanizeError } from "../../lib/errorWords";
import { CopyButton } from "../../components/CopyButton";
import { ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { toast, toastError } from "../../components/Toast";
import { Alert, Loading, SectionHeading } from "../../components/ui";
import { actorText } from "./auditGroups";
import { FindByEmail } from "./FindByEmail";

/** The panel's heading id: an erasure's Details scrolls to it. */
export const WORDS_KEPT_OUT_ID = "words-kept-out";

/**
 * "Words kept out after erasures": the entries speaker erasures left in the namespace,
 * which keep each erased person's turns out of later syncs, with what each kept out. An
 * entry names the person by counts only; its id, erasure, date, reference and requester
 * tell two apart. Namespace admins only; Remove lets later syncs write the turns again.
 */
export function SpeakerSuppressions({ onErasure }: { onErasure: (erasureId: string) => void }) {
  const identity = useIdentity();
  const reason = useOpReason("erasure.suppressions_list", identity.namespace);
  // The entries are a namespace's: with none picked there is nothing to list.
  if (reason !== null || !identity.namespace) return null;
  return <SuppressionsPanel org={identity.org} namespace={identity.namespace} onErasure={onErasure} />;
}

function SuppressionsPanel({
  org,
  namespace,
  onErasure,
}: {
  org: string;
  namespace: string;
  onErasure: (erasureId: string) => void;
}) {
  const [entries, setEntries] = useState<SuppressionEntry[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [personEmail, setPersonEmail] = useState("");
  const [reload, setReload] = useState(0);
  const [more, setMore] = useState(false);
  const [removing, setRemoving] = useState<SuppressionEntry | null>(null);
  // The signal of the list shown: Load more reads under it, so a page asked before a new
  // filter or reload is dropped (its cursor pages the old list), and so is one after unmount.
  const shown = useRef<AbortSignal | null>(null);

  useAbortableEffect(
    (signal, live) => {
      shown.current = signal;
      setError(null);
      setEntries(null);
      setMore(false);
      listSuppressions({ org, namespace }, { personEmail, signal })
        .then((page) => {
          if (!live()) return;
          setEntries(page.entries);
          setCursor(page.next_cursor);
        })
        .catch((e) => live() && setError(e));
    },
    [org, namespace, personEmail, reload],
  );

  const loadMore = async () => {
    const signal = shown.current;
    if (!cursor || more || !signal) return;
    setMore(true);
    try {
      const page = await listSuppressions({ org, namespace }, { personEmail, cursor, signal });
      if (signal.aborted) return;
      setEntries((listed) => [...(listed ?? []), ...page.entries]);
      setCursor(page.next_cursor);
    } catch (e) {
      if (!signal.aborted) toastError("Loading more entries failed", e, { read: true });
    } finally {
      if (!signal.aborted) setMore(false);
    }
  };

  let body: React.ReactNode;
  if (error) {
    body = <ListState kind="error" things="entries" error={error} onRetry={() => setReload((n) => n + 1)} />;
  } else if (entries === null) {
    body = <Loading label="Loading words kept out" />;
  } else if (entries.length === 0) {
    body = personEmail ? (
      <p className="text-sm text-text-muted">No entry in this namespace matches this email.</p>
    ) : (
      <p className="text-sm text-text-muted">
        No words are kept out. After a speaker erasure, Loom drops that person's words from later syncs and lists them
        here.
      </p>
    );
  } else {
    body = (
      <>
        <ul className="divide-y divide-border" aria-label="Words kept out after erasures">
          {entries.map((e) => (
            <EntryRow key={e.entry_id} entry={e} onErasure={onErasure} onRemove={() => setRemoving(e)} />
          ))}
        </ul>
        {cursor && (
          <Button type="secondary" htmlType="button" className="mt-2" loading={more} onClick={() => void loadMore()}>
            Load more
          </Button>
        )}
      </>
    );
  }

  return (
    <section aria-labelledby={WORDS_KEPT_OUT_ID} className="mt-8">
      <SectionHeading id={WORDS_KEPT_OUT_ID} level={3} label="Words kept out after erasures" focusable />
      <FindByEmail value={personEmail} onFind={setPersonEmail} clearLabel="Clear" />
      {body}
      {removing && (
        <RemoveDialog
          org={org}
          namespace={namespace}
          entry={removing}
          onClose={() => setRemoving(null)}
          onDone={() => {
            setRemoving(null);
            setReload((n) => n + 1);
          }}
        />
      )}
    </section>
  );
}

function EntryRow({
  entry: e,
  onErasure,
  onRemove,
}: {
  entry: SuppressionEntry;
  onErasure: (erasureId: string) => void;
  onRemove: () => void;
}) {
  const shortId = e.erasure_id.slice(0, 8);
  return (
    <li className="flex flex-wrap items-start justify-between gap-2 py-3">
      <div className="min-w-0 space-y-1 text-sm">
        <div className="font-mono text-xs">{e.entry_id}</div>
        <p className="break-words">
          {personText(e.identifiers)}
          {e.reference && ` · ${e.reference}`}
          {" · from erasure "}
          <Link
            component="button"
            type="button"
            size="sm"
            aria-label={`Open erasure ${e.erasure_id}`}
            onClick={() => onErasure(e.erasure_id)}
          >
            {shortId}
          </Link>
          {` on ${utcDate(e.created_at)}`}
          {e.requester && ` · requested by ${actorText(e.requester)}`}
          {` · ${keptOutText(e)}`}
        </p>
      </div>
      <Button type="secondary" htmlType="button" aria-label={`Remove entry ${e.entry_id}…`} onClick={onRemove}>
        Remove…
      </Button>
    </li>
  );
}

/** Remove one entry, typed in full: later syncs of the namespace write the person's
 *  turns again, and documents already rewritten stay as they are. */
function RemoveDialog({
  org,
  namespace,
  entry,
  onClose,
  onDone,
}: {
  org: string;
  namespace: string;
  entry: SuppressionEntry;
  onClose: () => void;
  onDone: () => void;
}) {
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inFlight = useRef(false);
  const mounted = useMounted();
  const id = useId();
  const matches = typed.trim() === entry.entry_id;

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (inFlight.current || !matches) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const r = await removeSuppression({ org, namespace }, entry.entry_id, entry.entry_id);
      toast(r.removed ? `Removed entry ${entry.entry_id}` : `Entry ${entry.entry_id} was already removed`, "ok");
      if (mounted.current) onDone();
    } catch (err) {
      if (mounted.current) setError(humanizeError(err));
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Remove the entry that keeps this person's words out of ${namespace}?`}
      className="w-full max-w-[560px]"
    >
      <form noValidate className="space-y-4" onSubmit={(e) => void submit(e)}>
        <div className="flex flex-wrap items-center gap-2">
          <code className="font-mono text-sm">{entry.entry_id}</code>
          <CopyButton
            text={entry.entry_id}
            label="Copy"
            copiedLabel="Entry id copied"
            ariaLabel={`Copy entry id ${entry.entry_id}`}
            className=""
          />
        </div>
        <p className="text-sm">{SUPPRESSION_RETURNS}</p>
        <TextField
          id={`${id}confirm`}
          label="Type the entry id to confirm"
          value={typed}
          onChange={setTyped}
          readOnly={busy}
        />
        {error && <Alert role="alert" state="danger" text={error} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!matches || busy} loading={busy}>
            Remove
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
