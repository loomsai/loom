import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listGrants } from "../api";
import { assignStewardship, getStewardship, type StewardTarget, type StewardshipRead } from "../api/stewardship";
import { RewrittenSinceMark } from "../components/RewrittenSinceMark";
import { Alert, Loading } from "../components/ui";
import { fieldError } from "../components/ui/fieldError";
import { ListTime } from "../components/ui/ListTime";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import {
  ABSENT,
  assignRefusal,
  DAYS_RANGE,
  MAX_DAYS,
  MIN_DAYS,
  problemLabel,
  stateLabel,
  stewardName,
  targetName,
} from "../lib/stewardship";
import { useOpReason } from "../lib/useOpReason";

/** The interval a first assignment starts from. */
const DEFAULT_DAYS = 90;

const PICKER_HINT = "People with a writer or admin grant on this namespace. Add one under Members.";

/**
 * Who answers for one shared memory or one document and how often it is reviewed, or the
 * namespace's fallback steward. It reads the target when it opens. An admin of the namespace changes the
 * steward and the interval; every other role sees the same facts and the role a change needs.
 * A refused change is said beside the field it is about.
 *
 * Mounted per target, so a draft never carries over to another item. `onOpenDocument` opens
 * the document of a host that holds it (the Library, in the place its row is in); without it
 * the document opens in the Library under the header's namespace.
 */
export function StewardshipDialog({
  org,
  namespace,
  target,
  onClose,
  onChanged,
  onOpenDocument,
}: {
  org: string;
  namespace: string;
  target: StewardTarget;
  onClose: () => void;
  onChanged?: () => void;
  onOpenDocument?: () => void;
}) {
  const mounted = useMounted();
  const me = useStore((s) => s.whoami?.subject ?? "");
  const assignReason = useOpReason("stewardship.assign", namespace);
  // An item (a memory or a document) takes an interval and a group; the namespace neither.
  const forItem = target.kind !== "namespace";
  const noun = target.kind === "document" ? "document" : "memory";
  const [read, setRead] = useState<StewardshipRead | null>(null);
  const [readError, setReadError] = useState<unknown>(null);
  // People a steward can be picked from: suggestions only, the field takes any account.
  const [people, setPeople] = useState<string[]>([]);
  const [steward, setSteward] = useState("");
  const [days, setDays] = useState(String(DEFAULT_DAYS));
  const [stewardError, setStewardError] = useState<string | null>(null);
  const [daysError, setDaysError] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const key = target.kind === "memory" ? `${target.agent}/${target.key}` : target.kind === "document" ? target.uri : "";

  useAbortableEffect(
    (signal, live) => {
      getStewardship({ org, namespace }, target, { signal })
        .then((r) => {
          if (!live()) return;
          setRead(r);
          setSteward(r.item?.steward ?? "");
          if (r.item?.review_every_days) setDays(String(r.item.review_every_days));
        })
        .catch((e: unknown) => live() && setReadError(e));
    },
    [org, namespace, target.kind, key],
  );
  useAbortableEffect(
    (signal, live) => {
      if (assignReason) return;
      listGrants({ org, namespace }, { signal })
        .then((page) => {
          if (!live()) return;
          // A person's subject has no prefix: a group, an agent, a service account and an end
          // user carry one, and `everyone` is the whole org.
          const able = page.rows
            .filter((g) => g.status === "active" && g.role !== "viewer")
            .map((g) => g.subject)
            .filter((s) => !s.includes(":") && s !== "everyone");
          // The caller first: an admin most often names themselves.
          setPeople([...able.filter((s) => s === me), ...able.filter((s) => s !== me)]);
        })
        // Suggestions only: without them the field still takes a typed account.
        .catch(() => {});
    },
    [org, namespace, assignReason, me],
  );

  const item = read?.item ?? null;
  // An item whose stewardship was ended keeps its row and reads as not assigned.
  const assigned = !!item && (!forItem || (item.review_every_days ?? 0) > 0);
  const submit = async () => {
    if (!read || busy || assignReason) return;
    const named = steward.trim();
    const interval = Number(days);
    if (forItem && !(Number.isInteger(interval) && interval >= MIN_DAYS && interval <= MAX_DAYS)) {
      setDaysError(DAYS_RANGE);
      return;
    }
    const change: { steward?: string; review_every_days?: number } = {};
    if (named.toLowerCase() !== (item?.steward ?? "")) change.steward = named;
    if (forItem && interval !== (item?.review_every_days ?? 0)) change.review_every_days = interval;
    if (!Object.keys(change).length) {
      onClose();
      return;
    }
    setBusy(true);
    setFailure(null);
    try {
      await assignStewardship({ org, namespace }, target, change);
      onChanged?.();
      if (!mounted.current) return;
      toast(forItem ? "Stewardship saved" : "Fallback steward saved", "ok");
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      const refusal = assignRefusal(e, forItem, target.kind === "document");
      if (refusal.field === "steward") setStewardError(refusal.text);
      else if (refusal.field === "interval" && forItem) setDaysError(refusal.text);
      else setFailure(refusal.text);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const hintId = "steward-hint";
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={target.kind === "namespace" ? "Fallback steward" : `Stewardship · ${targetName(target)}`}
      description={
        forItem
          ? `Who answers for this ${noun}, and how often it is reviewed.`
          : "Who acts on an item whose own steward cannot."
      }
      className="w-full max-w-[480px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          {readError ? (
            isOpAbsent(readError) ? (
              <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
            ) : (
              <Alert
                role="alert"
                state="danger"
                text={`Couldn't load stewardship: ${errorLine(readError, { read: true })}`}
              />
            )
          ) : !read ? (
            <Loading label="Loading stewardship" />
          ) : (
            <>
              {assigned && item ? (
                <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                  <dt className="text-text-muted">Steward</dt>
                  <dd className="m-0 flex min-w-0 flex-wrap items-center gap-2">
                    <span className="break-all">{item.steward ? stewardName(item.steward) : "Nobody"}</span>
                    {item.problem && <Badge text={problemLabel(item.problem)} state="warning" size="sm" />}
                    {!!item.responsible && item.responsible !== item.steward && (
                      <span className="text-text-muted">falls to {stewardName(item.responsible)}</span>
                    )}
                  </dd>
                  {forItem && (
                    <>
                      <dt className="text-text-muted">Review</dt>
                      <dd className="m-0 flex flex-wrap items-center gap-2">
                        every {item.review_every_days} days
                        {item.state && <Badge text={stateLabel(item.state)} state="neutral" size="sm" />}
                        {/* The link leaves the dialog: over the Library it would cover the document. */}
                        {item.rewritten_since_review && target.kind === "document" && (
                          <RewrittenSinceMark uri={target.uri} open={onOpenDocument} onOpen={onClose} />
                        )}
                      </dd>
                    </>
                  )}
                  {!!item.assigned_by && (
                    <>
                      <dt className="text-text-muted">Assigned</dt>
                      <dd className="m-0">
                        by {stewardName(item.assigned_by)}
                        {item.assigned_at && (
                          <>
                            , <ListTime time={item.assigned_at} />
                          </>
                        )}
                      </dd>
                    </>
                  )}
                </dl>
              ) : (
                <p className="m-0 text-sm">
                  {forItem
                    ? "No steward is assigned. A namespace admin can assign one."
                    : "No fallback steward is named. A namespace admin can name one."}
                </p>
              )}
              {assignReason ? (
                <p className="m-0 text-sm text-text-muted">{assignReason}</p>
              ) : (
                <>
                  <div>
                    <TextField
                      id="steward-name"
                      label="Steward"
                      placeholder="Pick or type an account"
                      list="steward-people"
                      autoComplete="off"
                      {...fieldError("steward-error", stewardError)}
                      aria-describedby={stewardError ? `steward-error ${hintId}` : hintId}
                      value={steward}
                      onChange={(v: string) => {
                        setSteward(v);
                        setStewardError(null);
                      }}
                      disabled={busy}
                    />
                    <datalist id="steward-people">
                      {people.map((s) => (
                        <option key={s} value={s} />
                      ))}
                    </datalist>
                    <p id={hintId} className="mt-1.5 text-xs text-text-muted">
                      {PICKER_HINT}
                      {forItem ? " Or a group, written group:<id>. Leave it empty to name nobody." : ""}
                    </p>
                  </div>
                  {forItem && (
                    <div>
                      <NumberField
                        id="steward-days"
                        label="Review every (days)"
                        {...fieldError("steward-days-error", daysError)}
                        aria-describedby={daysError ? "steward-days-error steward-days-hint" : "steward-days-hint"}
                        value={days}
                        onChange={(v: string) => {
                          setDays(v);
                          setDaysError(null);
                        }}
                        disabled={busy}
                      />
                      <p id="steward-days-hint" className="mt-1.5 text-xs text-text-muted">
                        From {MIN_DAYS} to {MAX_DAYS} days.
                      </p>
                    </div>
                  )}
                </>
              )}
            </>
          )}
          {failure && <Alert role="alert" state="danger" text={failure} />}
        </div>
        {/* A reader's view has nothing to cancel: the dialog's own Close closes it. */}
        {!assignReason && read && (
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="primary" htmlType="submit" disabled={busy} loading={busy}>
              Save
            </Button>
          </ModalFooter>
        )}
      </form>
    </Modal>
  );
}
