// Delete a skill or one revision of it: a confirmation that names what goes, then the
// server's answer, which says whether the deleted text has left its table yet.
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { deleteSkill, getSkill, heldRevisions, type SkillDeleteResponse } from "../../api";
import { Alert, Loading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

/** What a delete names: a namespace's skill, and the revision to delete or 0 for the whole
 *  skill. `served` says whether that revision is the one sessions are served. */
export interface DeleteTarget {
  namespace: string;
  name: string;
  revision: number;
  served?: boolean;
}

/** What is known of the skill before the whole of it is deleted: how many revisions it
 *  holds, read from the server, or why that is not known. */
type Count = { phase: "reading" } | { phase: "read"; revisions: number } | { phase: "failed"; error: unknown };

/** The confirmation and the answer. `onClose` gets whether a delete was answered, so the
 *  page behind reads again. */
export function DeleteSkillDialog({ target, onClose }: { target: DeleteTarget; onClose: (deleted: boolean) => void }) {
  const { org } = useIdentity();
  const { namespace, name, revision } = target;
  const whole = revision === 0;
  // A revision's delete names the revision; the whole skill's names how many go with it.
  const [count, setCount] = useState<Count>(whole ? { phase: "reading" } : { phase: "read", revisions: 1 });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // What the first call deleted, and whether the text is gone as of the last call.
  const [answer, setAnswer] = useState<SkillDeleteResponse | null>(null);
  const [textRemoved, setTextRemoved] = useState(false);
  const mounted = useMounted();

  useAbortableEffect(
    async (signal, live) => {
      if (!whole) return;
      try {
        const skill = await getSkill({ org, namespace }, { name, kind: "team" }, { history: true, signal });
        if (live()) setCount({ phase: "read", revisions: heldRevisions(skill).length });
      } catch (e) {
        if (live()) setCount({ phase: "failed", error: e });
      }
    },
    [org, namespace, name, whole],
  );

  // The delete, and its repeat: a repeat deletes nothing more and answers whether the text
  // is gone. It runs only on a press, never by itself: the server limits how often a
  // namespace deletes.
  const send = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const got = await deleteSkill({ org, namespace }, name, revision);
      if (!mounted.current) return;
      setAnswer((first) => first ?? got);
      setTextRemoved(got.text_removed === true);
    } catch (e) {
      if (mounted.current) setError(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const what = whole ? name : `revision ${revision} of ${name}`;
  const reason =
    count.phase === "reading"
      ? "Still reading the skill."
      : count.phase === "failed"
        ? "The skill could not be read, so what a delete removes is not known."
        : null;
  return (
    <Modal
      open
      onOpenChange={(o) => {
        if (!o && !busy) onClose(answer !== null);
      }}
      title={`Delete ${what}?`}
      className="w-full max-w-[520px]"
    >
      <div className="space-y-3 text-sm">
        {answer === null ? (
          <>
            {count.phase === "reading" && <Loading label="Reading the skill" layout="inline" />}
            {count.phase === "failed" && (
              <Alert role="alert" state="danger" text={humanizeError(count.error, { read: true })} />
            )}
            {count.phase === "read" && (
              <p className="m-0 wrap-anywhere">
                {whole ? (
                  <>
                    This deletes <span className="font-mono">{name}</span> and its{" "}
                    {count.revisions === 1 ? "1 revision" : `${count.revisions.toLocaleString()} revisions`} from{" "}
                    <span className="font-mono">{namespace}</span>. No session is served it afterwards.
                  </>
                ) : target.served ? (
                  `Revision ${revision} is the served one: the skill stops being served, and no older revision is served in its place.`
                ) : (
                  `Revision ${revision} is not the served one: what sessions are served stays as it is.`
                )}
              </p>
            )}
            <p className="m-0 text-text-muted">
              A deleted revision cannot be brought back. The rows about it in the audit log stay.
            </p>
          </>
        ) : (
          <div role="status" className="space-y-1">
            <p className="m-0 wrap-anywhere">{deletedLine(what, whole, answer.deleted_revisions)}</p>
            {answer.archived && <p className="m-0">The skill is archived: no revision is served.</p>}
            <p className="m-0">
              {textRemoved ? `No text of this ${whole ? "skill" : "revision"} is left.` : "Removal started."}
            </p>
          </div>
        )}
        {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      </div>
      <ModalFooter>
        {answer === null ? (
          <>
            <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onClose(false)}>
              Cancel
            </Button>
            <Unavailable reason={reason}>
              <BusyButton type="danger" htmlType="button" busy={busy} onClick={() => void send()}>
                Delete
              </BusyButton>
            </Unavailable>
          </>
        ) : (
          <>
            {/* The removal runs after the call answers: asking again is how it is checked. */}
            {!textRemoved && (
              <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void send()}>
                Check again
              </BusyButton>
            )}
            <Button type="primary" htmlType="button" onClick={() => onClose(true)}>
              Done
            </Button>
          </>
        )}
      </ModalFooter>
    </Modal>
  );
}

/** What the first call deleted, in the server's count. */
function deletedLine(what: string, whole: boolean, deleted: number): string {
  if (!deleted) return `Nothing was deleted: there is no ${what}, or it was deleted before.`;
  if (!whole) return `Deleted ${what}.`;
  return `Deleted ${what}: ${deleted === 1 ? "1 revision" : `${deleted.toLocaleString()} revisions`}.`;
}

/** A page's Delete control with its confirmation. It stays in view, unavailable with the
 *  reason, for an account that is not an administrator of the skill's namespace. */
export function DeleteSkillButton({
  target,
  label,
  onDeleted,
}: {
  target: DeleteTarget;
  label: string;
  onDeleted: () => void;
}) {
  const reason = useOpReason("skill.delete", target.namespace);
  const [open, setOpen] = useState(false);
  return (
    <>
      <Unavailable reason={reason}>
        <Button type="secondary" htmlType="button" iconLeft="trash" onClick={() => setOpen(true)}>
          {label}
        </Button>
      </Unavailable>
      {open && (
        <DeleteSkillDialog
          target={target}
          onClose={(deleted) => {
            setOpen(false);
            if (deleted) onDeleted();
          }}
        />
      )}
    </>
  );
}
