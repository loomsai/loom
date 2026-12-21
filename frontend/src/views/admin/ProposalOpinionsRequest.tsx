import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ApiError, type Identity } from "../../api";
import { curatorOpinionsRequest, type CuratorOpinionsRequest, type CuratorStatus } from "../../api/curator";
import { CHANGED_BY } from "../../components/CuratorSetup";
import { toast } from "../../components/Toast";
import { Modal, ModalFooter, type ModalProps } from "../../components/ui/Modal";
import { Unavailable } from "../../components/ui/Unavailable";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";

/** The most proposals one request names; the server refuses more. */
export const OPINIONS_MAX = 20;
export const OPINIONS_OVER = `Ask about at most ${OPINIONS_MAX} proposals at a time.`;

const SENT_TO =
  "The namespace's guide and each proposal's text, cut to 2,000 characters, go to the deployment's model provider.";
const NOTHING_ASKED = "Every selected proposal was passed over.";
const LIST = "m-0 mt-1 max-h-[30vh] list-none divide-y divide-stroke overflow-auto rounded border border-stroke p-0";

/** What the plan read or the request answered when it failed. `retry` offers the plan
 *  again; a prerequisite or an open request is not changed by asking twice. */
interface Refusal {
  text: string;
  retry: boolean;
}

/** Why opinions cannot be asked for while the prerequisite `gate` does not hold. Its
 *  `title` is what holds once it is met, so it is said as what opinions need. */
function unmetLine(gate: string, title: string, changedBy: string): string {
  const who = CHANGED_BY[changedBy] ?? changedBy;
  // The gate's title says the mode is on, which it is in a mode other than assist.
  if (gate === "mode") return `Opinions are asked for in assist mode. ${who} can change the namespace's curator mode.`;
  return `Opinions need this first: ${title}. ${who} can change this.`;
}

/** Why the model cannot be asked for opinions now, from a `curator.status` answer: the
 *  first prerequisite of a pass or of its opinions that does not hold, in the server's
 *  order, with the mode met by assist alone, as `first_unmet`
 *  (server/memory/app/curator_gates.py) refuses a request; null when each holds or no
 *  answer was read. A prerequisite the answer could not read (`degraded`) is passed over:
 *  the dialog's plan says whether it holds. */
export function opinionsGate(status: Pick<CuratorStatus, "setup" | "mode" | "degraded"> | null): string | null {
  const unmet = status?.setup?.find(
    (s) =>
      (s.needed_for === "pass" || s.needed_for === "opinions") &&
      !status.degraded?.includes(`curator.status: prerequisite_unread (${s.code})`) &&
      !(s.code === "mode" ? status.mode === "assist" : s.met),
  );
  return unmet ? unmetLine(unmet.code, unmet.title, unmet.changed_by) : null;
}

function refusalOf(err: unknown): Refusal {
  if (err instanceof ApiError && err.status === 409) {
    const { gate, title, changed_by, request_id, state } = err.detail;
    if (typeof gate === "string" && typeof title === "string") {
      return { text: unmetLine(gate, title, String(changed_by)), retry: false };
    }
    if (typeof request_id === "string" && request_id) {
      const open = state === "running" ? "running" : "queued";
      return { text: `A request for opinions is already ${open} in this namespace.`, retry: false };
    }
  }
  if (err instanceof ApiError && err.status === 503) {
    return { text: "The curator is busy in this namespace.", retry: true };
  }
  return { text: humanizeError(err), retry: true };
}

function costWords(estimate: CuratorOpinionsRequest["estimate"]): string {
  if (estimate.usd === null) return "Estimated cost: unknown, the model has no listed price";
  const calls = `${estimate.calls.toLocaleString()} ${estimate.calls === 1 ? "call" : "calls"}`;
  return `Estimated cost: $${estimate.usd.toFixed(4)} for ${calls}`;
}

/**
 * The plan of a request for the model's opinion on the proposals `ids`, read when the
 * dialog opens, and the button that files it. Nothing is sent to a model before "Ask the
 * model", and Cancel and Escape send nothing more. `ids` null keeps the dialog closed.
 */
export function ProposalOpinionsRequest({
  ids,
  scope,
  onClose,
  onSent,
  layer,
}: {
  ids: string[] | null;
  scope: Pick<Identity, "org" | "namespace">;
  onClose: () => void;
  /** "confirm" when the dialog opens over another one. */
  layer?: ModalProps["layer"];
  /** The request was filed: its id, as `curator.status` reports it. */
  onSent?: (requestId: string) => void;
}) {
  const [plan, setPlan] = useState<CuratorOpinionsRequest | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [busy, setBusy] = useState(false);
  const [read, setRead] = useState(0);
  const cancel = useRef<HTMLButtonElement>(null);

  useAbortableEffect(
    async (signal, live) => {
      setPlan(null);
      setRefusal(null);
      if (ids === null) return;
      try {
        const answer = await curatorOpinionsRequest(scope, { memoryIds: ids, dryRun: true, signal });
        if (live()) setPlan(answer);
      } catch (e) {
        if (live()) setRefusal(refusalOf(e));
      }
    },
    [ids, scope.org, scope.namespace, read],
  );

  const send = async () => {
    if (ids === null || busy || !plan) return;
    setBusy(true);
    try {
      // The request names only the rows the plan would ask about: a row it passed over
      // cannot become a call the admin was not shown.
      const asked = plan.asked.map((p) => p.memory_id);
      const answer = await curatorOpinionsRequest(scope, { memoryIds: asked, dryRun: false });
      if (answer.state !== "queued") {
        // Nothing left to ask about: the plan of every selected row is read again.
        setPlan(null);
        setRead((n) => n + 1);
        return;
      }
      const count = answer.asked.length;
      toast(`Asked the model about ${count.toLocaleString()} ${count === 1 ? "proposal" : "proposals"}`, "ok");
      onSent?.(answer.request_id);
      onClose();
    } catch (e) {
      setPlan(null);
      setRefusal(refusalOf(e));
    } finally {
      setBusy(false);
    }
  };

  const minutes = Math.ceil((plan?.starts_within_s ?? 0) / 60);
  return (
    <Modal
      open={ids !== null}
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Get opinions"
      description="Ask the deployment's model whether each selected proposal fits the namespace's guide."
      className="w-full max-w-[640px]"
      layer={layer}
      // Enter on a plan that has just opened does not send it.
      onOpenAutoFocus={(e) => {
        e.preventDefault();
        cancel.current?.focus();
      }}
    >
      {refusal ? (
        <p role="alert" className="m-0 text-sm">
          {refusal.text}
        </p>
      ) : !plan ? (
        <p role="status" className="m-0 text-sm">
          Reading the plan…
        </p>
      ) : (
        <div className="space-y-3 text-sm">
          {plan.asked.length > 0 && (
            <div>
              <p className="m-0 font-medium">Asked about</p>
              <ul aria-label="Proposals to ask about" className={LIST}>
                {plan.asked.map((p) => (
                  <li key={p.memory_id} className="px-3 py-1.5 font-mono text-xs break-all">
                    {p.memory_key}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {plan.passed_over.length > 0 && (
            <div>
              <p className="m-0 font-medium">Passed over, at no cost</p>
              <ul aria-label="Proposals passed over" className={LIST}>
                {plan.passed_over.map((p) => (
                  <li key={p.memory_id} className="px-3 py-1.5">
                    <span className="block font-mono text-xs break-all">{p.memory_key || p.memory_id}</span>
                    {p.title}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <p className="m-0">{costWords(plan.estimate)}</p>
          <p className="m-0">{SENT_TO}</p>
          <p className="m-0">
            Starts at the curator's next check, within {minutes} {minutes === 1 ? "minute" : "minutes"}; it cannot be
            withdrawn once sent.
          </p>
        </div>
      )}
      <ModalFooter>
        <Button ref={cancel} type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        {refusal?.retry && (
          <Button type="secondary" htmlType="button" onClick={() => setRead((n) => n + 1)}>
            Retry
          </Button>
        )}
        {plan && (
          <Unavailable reason={plan.asked.length === 0 ? NOTHING_ASKED : null}>
            <Button htmlType="button" disabled={busy} onClick={() => void send()}>
              Ask the model
            </Button>
          </Unavailable>
        )}
      </ModalFooter>
    </Modal>
  );
}
