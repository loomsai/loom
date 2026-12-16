import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { getConversationWindow, type ConversationHit, type ConversationWindow, type Identity } from "../api";
import { ListTime, Loading } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { Modal } from "../components/ui/Modal";
import { ScopeBadge } from "../components/ScopeBadge";
import {
  MessageBody,
  ROLE_META,
  RoleBadge,
  speakerLabel,
  threadTitle,
  UNTITLED_THREAD,
  type ReplayThread,
} from "../components/ThreadReplayDialog";
import { deleteSession } from "../flows/ThreadActions";
import { useAbortableEffect } from "../lib/hooks";

/** Turns read on each side of the hit's turn. */
const WINDOW = 10;

/** The hit whose turns are open: its ref, the namespace to read it in, and the name its row
 *  shows until the answer names the session. A `?ref=` link has no hit. */
export interface OpenTurns {
  ref: string;
  namespace: string;
  knownTitle?: string;
  /** The search hit opened: the whole thread opens scrolled to its turn. */
  hit?: ConversationHit;
}

/**
 * The turns around one search hit (conversation.get with its ref), the hit's turn
 * highlighted. It reads a recorded session and a session kept only for memories alike, so
 * every hit opens here; a recorded one also offers its whole thread. Delete my session shows
 * when the answer says the caller may delete the session.
 */
export function TurnWindowDialog({
  identity,
  open,
  onClose,
  onOpenThread,
  onDeleted,
}: {
  identity: Identity;
  open: OpenTurns | null;
  onClose: () => void;
  /** Open the session's whole thread in the replay, in the namespace it was read in. */
  onOpenThread: (thread: ReplayThread) => void;
  /** Called once a delete was sent. */
  onDeleted: () => void;
}) {
  const [answer, setAnswer] = useState<ConversationWindow | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [retries, setRetries] = useState(0);
  const [deleting, setDeleting] = useState(false);
  const hitTurn = useRef<HTMLDivElement>(null);

  useAbortableEffect(
    (signal, live) => {
      setAnswer(null);
      setError(null);
      if (!open) return;
      // `identity` is read for the org; a new `open` object is the trigger.
      getConversationWindow({ org: identity.org, namespace: open.namespace }, open.ref, { window: WINDOW, signal })
        .then((a) => {
          if (live()) setAnswer(a);
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [open, retries],
  );

  // Once the turns land, the hit's turn scrolls into view.
  useEffect(() => {
    if (!answer?.found) return;
    const t = setTimeout(() => hitTurn.current?.scrollIntoView?.({ block: "center", behavior: "smooth" }), 60);
    return () => clearTimeout(t);
  }, [answer]);

  // The answer's own title, else the name the hit's row showed, else the first thing the
  // user said in the turns read.
  const firstUserTurn = answer?.turns.find((t) => t.said === "user")?.content;
  const title = threadTitle(answer?.title) || open?.knownTitle || threadTitle("", firstUserTurn) || UNTITLED_THREAD;
  // The server may find the session in another of the caller's namespaces than the one asked.
  const namespace = answer?.namespace || open?.namespace || identity.namespace;
  const recorded = answer?.found === true && answer.source === "conversation";
  const canDelete = answer?.found === true && answer.deletable === true;

  // The replay's turns name no writer, so it takes the session's from the hit's turn.
  const openWholeThread = () => {
    if (!answer || !open) return;
    onOpenThread({
      thread_id: answer.thread_id,
      namespace,
      hit: open.hit,
      knownTitle: title,
      by: answer.turns.find((t) => t.ref === open.ref)?.by,
    });
  };

  const removeSession = async () => {
    if (!answer) return;
    setDeleting(true);
    try {
      // The delete spans every agent's turns of the session, so it names none.
      if (await deleteSession({ org: identity.org, namespace }, "-", answer.thread_id, title)) onDeleted();
    } finally {
      setDeleting(false);
    }
  };

  return (
    <Modal
      open={open !== null}
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title={title}
      className="max-w-[820px] w-full"
      initialFocus="dialog"
    >
      {namespace !== identity.namespace && (
        <div className="mt-1">
          <ScopeBadge kind="namespace" value={namespace} />
        </div>
      )}
      {(recorded || canDelete) && answer && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {recorded && (
            <Button type="secondary" htmlType="button" onClick={openWholeThread}>
              Open the whole thread
            </Button>
          )}
          {canDelete && (
            <Button
              type="danger"
              htmlType="button"
              iconLeft="trash"
              loading={deleting}
              disabled={deleting}
              onClick={() => void removeSession()}
            >
              Delete my session
            </Button>
          )}
        </div>
      )}
      <div className="mt-4">
        {answer === null && error === null && <Loading label="Loading turns" />}
        {error !== null && (
          <ListState kind="error" things="the turns" error={error} onRetry={() => setRetries((n) => n + 1)} />
        )}
        {answer && !answer.found && (
          <div className="text-center text-sm text-text-muted py-12">
            This turn can't be shown. It may have been deleted.
          </div>
        )}
        {answer?.found && (
          <section aria-label="Turns" className="space-y-2.5">
            {answer.turns.map((t) => {
              const isHit = t.ref === open?.ref;
              return (
                <div
                  key={t.ref}
                  ref={isHit ? hitTurn : undefined}
                  data-highlighted={isHit || undefined}
                  className={`thread-turn rounded-lg px-3 py-2 ${ROLE_META[t.said].card}`}
                >
                  <div className="flex items-center gap-2 mb-1">
                    <RoleBadge label={speakerLabel(t.said, t.by)} />
                    <ListTime time={t.ts} quiet className="text-xs text-text-muted ml-auto" />
                  </div>
                  <MessageBody content={t.content} />
                  {t.truncated && <p className="mt-1 text-xs text-text-muted">The rest of this turn is not shown.</p>}
                </div>
              );
            })}
          </section>
        )}
      </div>
    </Modal>
  );
}
