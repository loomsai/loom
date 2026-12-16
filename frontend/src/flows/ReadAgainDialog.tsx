/**
 * Read a stopped channel of a Slack source again: the update's check (a `read_again`
 * without the members' statement, which writes nothing) confirms the channel is public,
 * not shared and has the app, and answers the notice; once the person ticks that they
 * posted it, the update reads the channel from now, with the threads of the source's
 * earlier days.
 */
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  channelName,
  READ_AGAIN_NOT_APPLIED,
  slackRefusalLines,
  type KnowledgeSourceChannel,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { SlackAttestation, SlackRefusal } from "./SlackNotice";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** The dialog's body: what the check confirms and what is read. */
export function readAgainBody(channel: string, days: number): string {
  const reads =
    days === 0
      ? "It then reads the channel from now on."
      : `It then reads the channel from now, and threads started in the ${days === 1 ? "day" : `${days} days`} before.`;
  return `Loom checks that ${channel} is public, not shared with another organisation, and that the app is in it. ${reads}`;
}

/** The update's check answered with the notice: the channel is readable. */
function noticeAsked(e: unknown): e is ApiError {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === "members_not_notified";
}

/** An older build does not read `read_again`, so it refuses an update that changes nothing
 *  else with these words, and writes nothing. */
const OLDER_BUILD_REFUSAL = "name a channel to add or remove, mine_decisions or repo";

function olderBuildRefused(e: unknown): boolean {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.serverMessage === OLDER_BUILD_REFUSAL;
}

export function ReadAgainDialog({
  org,
  namespace,
  source,
  channel,
  backfillDays,
  onDone,
  onClose,
}: {
  org: string;
  namespace: string;
  /** The source's name. */
  source: string;
  channel: KnowledgeSourceChannel;
  /** The source's days of earlier threads. */
  backfillDays: number;
  /** The server read the channel again. */
  onDone: () => void;
  onClose: () => void;
}) {
  const mounted = useMounted();
  const expired = useStore((s) => s.sessionExpired);
  const label = channelName(channel);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const [busy, setBusy] = useState<"check" | "save" | null>(null);
  // The notice the check answered; null before a passed check.
  const [notice, setNotice] = useState<string | null>(null);
  const [ticked, setTicked] = useState(false);
  const [refusal, setRefusal] = useState<string[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Answered: the dialog's close leaves the focus to Source details, which moves it to the
  // channel's row once the reloaded list shows it.
  const done = useRef(false);

  const finish = () => {
    done.current = true;
    onDone();
    onClose();
  };

  const failed = (e: unknown) => {
    if (olderBuildRefused(e)) {
      setError(READ_AGAIN_NOT_APPLIED);
      return;
    }
    const lines = slackRefusalLines(e);
    if (lines) setRefusal(lines);
    else setError(humanizeError(e));
  };

  const check = async () => {
    if (busy || expired) return;
    setBusy("check");
    setRefusal(null);
    setError(null);
    setNotice(null);
    setTicked(false);
    const controller = new AbortController();
    request.current = controller;
    try {
      // Without the statement the update writes nothing and always refuses: with the notice
      // once the channel is found readable.
      await updateKnowledgeSource(
        { org, namespace },
        source,
        { read_again: [channel.id] },
        { signal: controller.signal },
      );
    } catch (e) {
      if (!mounted.current) return;
      if (noticeAsked(e)) setNotice(typeof e.detail.notice === "string" ? e.detail.notice : "");
      else failed(e);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const save = async () => {
    if (busy || expired || notice === null || !ticked) return;
    setBusy("save");
    setRefusal(null);
    setError(null);
    try {
      await updateKnowledgeSource({ org, namespace }, source, {
        read_again: [channel.id],
        members_notified: true,
      });
      if (mounted.current) finish();
    } catch (e) {
      if (mounted.current) failed(e);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <DialogFrame
      open
      layer="confirm"
      onOpenChange={(open) => {
        if (!open && busy !== "save") onClose();
      }}
      onCloseAutoFocus={(event) => {
        if (done.current) event.preventDefault();
      }}
      title={`Read ${label} again`}
      description={readAgainBody(label, backfillDays)}
      footer={
        <>
          <CancelButton disabled={busy === "save"} />
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "save"}
            disabled={busy !== null || expired || notice === null || !ticked}
            onClick={() => void save()}
          >
            {busy === "save" ? "Reading again…" : "Read again"}
          </Button>
        </>
      }
    >
      {expired && <ErrorNote>Your session ended: sign in again to read this channel again.</ErrorNote>}
      {notice === null && (
        <div>
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "check"}
            disabled={busy !== null || expired}
            onClick={() => void check()}
          >
            {busy === "check" ? `Checking ${label}` : refusal || error ? "Check again" : "Check"}
          </Button>
        </div>
      )}
      {notice !== null && (
        <SlackAttestation
          notice={notice}
          names={[label]}
          days={backfillDays}
          checked={ticked}
          onChange={setTicked}
          disabled={busy !== null}
          again
        />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
