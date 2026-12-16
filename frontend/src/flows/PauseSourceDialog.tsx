/**
 * Pausing and resuming a worker source, from its row in the Sources list. The dialog asks
 * first, sends the flag alone, and words what the server answered of the stored copies.
 * Loaded on first use, behind `lazy()`.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { pauseSource } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { copiesWords, isAssignedSource, WORKER_CONTROL_UNSERVED, type KnowledgeSource } from "../lib/knowledgeSources";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

export function PauseSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  source,
  paused,
  onDone,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** The worker source's list entry. */
  source: KnowledgeSource;
  /** The state asked for: true pauses, false resumes. */
  paused: boolean;
  /** The server answered: the list is read again. */
  onDone: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { name } = source;
  const assigned = isAssignedSource(source);
  // Nothing verifies a paused assigned source, so its pause is the one action here that
  // starts an expiry: its two times are shown before the person confirms.
  const { copies_withheld_at, copies_delete_at } = source.sync;
  const expiry =
    paused && assigned && copies_withheld_at && copies_delete_at
      ? copiesWords({ copies: "expiring", copies_withheld_at, copies_delete_at })
      : "";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await pauseSource({ org, namespace }, name, paused);
      const said = copiesWords(out, paused ? "pause" : "resume");
      toast(`${paused ? "Paused" : "Resumed"} ${name}.${said ? ` ${said}` : ""}`, "ok");
      onDone();
      onOpenChange(false);
    } catch (e) {
      setError(e instanceof ApiError && e.code === "SOURCE_WORKER_OWNED" ? WORKER_CONTROL_UNSERVED : humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`${paused ? "Pause" : "Resume"} ${name}?`}
      description={
        !paused
          ? undefined
          : assigned
            ? "Its worker stops syncing it until it is resumed."
            : "Loom stops reading it until it is resumed."
      }
      footer={
        <>
          <CancelButton />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            {paused ? "Pause" : "Resume"}
          </Button>
        </>
      }
    >
      {expiry && <p className="text-sm">{expiry}</p>}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
