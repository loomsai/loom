import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { getNamespace, setCollectionBudget, type CollectionBudgetPolicy, type CollectionEntry } from "../api";
import { collectionTitle } from "../lib/collections";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { invalidateShared } from "../lib/sharedReads";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, Loading } from "../components/ui";
import { fieldError } from "../components/ui/fieldError";
import { toast } from "../components/Toast";

/** The collection cap is stored as a 32-bit float: show the shortest decimal that rounds to it. */
function shownCap(value: number): string {
  for (let digits = 1; digits <= 9; digits++) {
    const shown = Number(value.toPrecision(digits));
    if (Math.fround(shown) === value) return String(shown);
  }
  return String(value);
}

/** The largest cap the server accepts, in USD. */
const MAX_CAP_USD = 1_000_000;
const CAP_RANGE = "Enter a number from 0 to 1,000,000.";

/** Why a cap field's text is not a cap the server accepts, or null. */
function capProblem(text: string): string | null {
  const value = Number(text);
  return text.trim() && Number.isFinite(value) && value >= 0 && value <= MAX_CAP_USD ? null : CAP_RANGE;
}

/** Mounted per collection and open session, so a draft cannot target another collection. */
export function CollectionBudgetDialog({
  org,
  collection,
  onClose,
}: {
  org: string;
  collection: CollectionEntry;
  onClose: () => void;
}) {
  const mounted = useMounted();
  const [stored, setStored] = useState<CollectionBudgetPolicy | null>(null);
  const [cap, setCap] = useState("");
  const [userCap, setUserCap] = useState("");
  const [inbox, setInbox] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [capError, setCapError] = useState<string | null>(null);
  const [userCapError, setUserCapError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const row = await getNamespace({ org, namespace: collection.namespace }, { signal });
        if (!live()) return;
        if (!row) throw new Error("Collection settings not found");
        const policy = {
          daily_cost_cap_usd: row.daily_cost_cap_usd ?? 0,
          daily_user_cost_cap_usd: row.daily_user_cost_cap_usd ?? 0,
          budget_alert_inbox: row.budget_alert_inbox ?? "",
        };
        setStored(policy);
        setCap(shownCap(policy.daily_cost_cap_usd));
        setUserCap(String(policy.daily_user_cost_cap_usd));
        setInbox(policy.budget_alert_inbox);
      } catch (e) {
        if (live()) setError(humanizeError(e, { read: true }));
      }
    },
    [org, collection.namespace],
  );

  const submit = async () => {
    if (!stored || busy) return;
    const patch: Partial<CollectionBudgetPolicy> = {};
    const next = {
      daily_cost_cap_usd: Number(cap),
      daily_user_cost_cap_usd: Number(userCap),
      budget_alert_inbox: inbox.trim(),
    };
    const problems = [capProblem(cap), capProblem(userCap)];
    setCapError(problems[0]);
    setUserCapError(problems[1]);
    if (problems.some(Boolean)) {
      setError(null);
      return;
    }
    // The field shows the stored cap rounded, so an unedited field is compared as text.
    if (cap.trim() !== shownCap(stored.daily_cost_cap_usd)) patch.daily_cost_cap_usd = next.daily_cost_cap_usd;
    if (next.daily_user_cost_cap_usd !== stored.daily_user_cost_cap_usd)
      patch.daily_user_cost_cap_usd = next.daily_user_cost_cap_usd;
    if (next.budget_alert_inbox !== stored.budget_alert_inbox) patch.budget_alert_inbox = next.budget_alert_inbox;
    if (!Object.keys(patch).length) {
      onClose();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await setCollectionBudget(org, collection.namespace, patch);
      invalidateShared(`budget:${org}/${collection.namespace}`);
      if (!mounted.current) return;
      toast("Budget settings saved", "ok");
      onClose();
    } catch (e) {
      if (mounted.current) setError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Budget · ${collectionTitle(collection)}`}
      className="w-full max-w-[480px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          {!stored && !error && <Loading label="Loading collection budget" />}
          {stored && (
            <>
              <p id="collection-budget-help" className="text-sm text-text-muted">
                Caps count spend over the current hour and the 24 before it. 0 inherits the server default. The
                collection cap still applies to the collection as a whole. Reaching a cap pauses capped model work
                (questions over documents are declined) until spend drops below it; writes are still accepted.
              </p>
              <NumberField
                id="collection-cost-cap"
                label="Daily cost cap (USD)"
                {...fieldError("collection-cost-cap-error", capError)}
                aria-describedby={
                  capError ? "collection-cost-cap-error collection-budget-help" : "collection-budget-help"
                }
                step="any"
                value={cap}
                onChange={(value: string) => {
                  setCap(value);
                  setCapError(null);
                }}
                disabled={busy}
              />
              <NumberField
                id="collection-user-cap"
                label="Daily cap per user (USD)"
                {...fieldError("collection-user-cap-error", userCapError)}
                aria-describedby={
                  userCapError ? "collection-user-cap-error collection-budget-help" : "collection-budget-help"
                }
                step="any"
                value={userCap}
                onChange={(value: string) => {
                  setUserCap(value);
                  setUserCapError(null);
                }}
                disabled={busy}
              />
              <TextField
                id="collection-budget-inbox"
                label="Budget warning inbox"
                aria-describedby="collection-budget-inbox-help"
                maxLength={128}
                value={inbox}
                onChange={setInbox}
                disabled={busy}
              />
              <p id="collection-budget-inbox-help" className="mt-1.5 text-xs text-text-muted">
                An existing task inbox owned by this collection. Leave blank to disable warnings.
              </p>
            </>
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={!stored || busy} loading={busy}>
            Save budget
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
