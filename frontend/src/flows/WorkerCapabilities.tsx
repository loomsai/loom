/**
 * What the server behind a person's own worker account supports, from a connected account
 * in the Worker accounts dialog and from the menu of a registered worker source its owner
 * looks at. The read goes through the worker to the server, so it is made when the panel
 * opens and its answer is kept nowhere: opening it again asks again, and closing it ends a
 * request in flight. Only an `ok` answer shows rows; every other answer is one sentence.
 * The panel reports and changes nothing. Loaded on first use, behind `lazy()`.
 */
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { workerCapabilities, type WorkerCapabilities } from "../api/knowledgeSources";
import { Alert, Loading } from "../components/ui";
import { Modal } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { CAPABILITY_ROWS, capabilityWord } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { workerCapabilityStatusWords } from "../lib/workerStatusWords";

// The statuses that say the same call may answer a moment later.
const RETRIABLE = new Set(["overloaded", "timeout"]);

type State =
  | { kind: "loading" }
  | { kind: "ok"; answer: WorkerCapabilities }
  | { kind: "said"; words: string; retry: boolean }
  | { kind: "error"; error: unknown };

export function WorkerCapabilitiesDialog({
  org,
  namespace,
  workerId,
  profileDigest,
  connectionId,
  onClose,
}: {
  org: string;
  namespace: string;
  /** The account asked about: its worker, its profile and the caller's own connection. */
  workerId: string;
  profileDigest: string;
  connectionId: string;
  onClose: () => void;
}) {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [nonce, setNonce] = useState(0);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await workerCapabilities(org, namespace, { workerId, profileDigest, connectionId }, { signal });
        if (!live()) return;
        setState(
          answer.status === "ok"
            ? { kind: "ok", answer }
            : {
                kind: "said",
                words: workerCapabilityStatusWords(answer.status),
                retry: RETRIABLE.has(answer.status),
              },
        );
      } catch (e) {
        if (!live()) return;
        setState(
          isOpAbsent(e)
            ? { kind: "said", words: "This server does not report what it supports.", retry: false }
            : { kind: "error", error: e },
        );
      }
    },
    [org, namespace, workerId, profileDigest, connectionId, nonce],
  );

  const again = (
    <Button
      type="secondary"
      htmlType="button"
      onClick={() => {
        setState({ kind: "loading" });
        setNonce((n) => n + 1);
      }}
    >
      Try again
    </Button>
  );
  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title="What this server supports"
      description="What the server behind this account offers Loom, as it answers now."
      className="w-full max-w-[560px]"
      // It also opens over the Worker accounts dialog.
      layer="confirm"
      initialFocus="dialog"
    >
      <div className="space-y-3">
        {state.kind === "loading" && <Loading label="Asking the server what it supports" />}
        {state.kind === "said" && (
          <p role="status" className="m-0 text-sm text-text-muted">
            {state.words}
          </p>
        )}
        {state.kind === "error" && (
          <Alert role="alert" state="danger" text={humanizeError(state.error, { read: true })} />
        )}
        {((state.kind === "said" && state.retry) || state.kind === "error") && again}
        {state.kind === "ok" && (
          // A description list: a screen reader reads a row's label, word and sentence together.
          <dl className="m-0 divide-y divide-border">
            {CAPABILITY_ROWS.map((row) => {
              const word = capabilityWord(state.answer[row.key]);
              return (
                <div key={row.key} className="grid grid-cols-[1fr_auto] items-baseline gap-x-3 gap-y-1 py-2 text-sm">
                  <dt className="font-medium">{row.label}</dt>
                  <dd className="m-0">
                    {/* The word is text; its tone only repeats it. */}
                    <Badge text={word.text} state={word.tone === "ok" ? "success" : "neutral"} size="sm" />
                  </dd>
                  <dd className="col-span-2 m-0 text-xs text-text-muted">{row.sentence}</dd>
                </div>
              );
            })}
          </dl>
        )}
      </div>
    </Modal>
  );
}
