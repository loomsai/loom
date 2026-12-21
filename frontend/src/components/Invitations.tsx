import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  cancelInvite,
  INVITES_READ,
  inviteLink,
  listInvites,
  type InviteResult,
  type OpenInvite,
} from "../api/invites";
import { errorLine } from "../lib/errorWords";
import { fmtInt, listTimeTitle } from "../lib/format";
import { CopyButton } from "./CopyButton";
import { subjectLabel } from "../lib/grantSubject";
import { toast, toastError } from "./Toast";

type Scope = { org: string; namespace: string };

/** The links adds made, newest first, in one status region that stays mounted, so a link
 *  added to it is announced, and only that one (`aria-atomic` false, as the toasts'). */
export function InviteLinks({
  links,
  className,
}: {
  links: { email: string; result: InviteResult }[];
  className?: string;
}) {
  return (
    <div
      role="status"
      aria-atomic="false"
      aria-label="Invitation links"
      className={links.length ? className : undefined}
    >
      {links.map((x) => (
        <InviteSent key={x.result.invite_id} email={x.email} result={x.result} />
      ))}
    </div>
  );
}

/** What an invitation by email did: the link, and whether the server emailed it. */
function InviteSent({ email, result }: { email: string; result: InviteResult }) {
  const link = inviteLink(result);
  return (
    <div className="space-y-2 rounded-lg border border-border p-3 text-sm">
      <p>
        {result.emailed
          ? `Emailed an invitation to ${email}. You can also send them this link:`
          : `No account in this org has verified ${email}. Send them this link:`}
      </p>
      <div className="flex items-center gap-2">
        <code className="code-inline min-w-0 flex-1 truncate text-xs">{link}</code>
        <CopyButton text={link} label="Copy link" ariaLabel={`Copy link for ${email}`} className="shrink-0" />
      </div>
      <p className="text-xs text-text-muted">
        It works once, until {listTimeTitle(result.expires_at)}: whoever opens it signed in gets the role, under the
        account they sign in with.
      </p>
    </div>
  );
}

/** The namespace's open invitations, each with Cancel; nothing while there are none, and a
 *  failed read with Retry. `version` changes to read them again after an invitation is made.
 *  `onJoined` reads the members again when a link turns out to have been used meanwhile;
 *  `onClosed` names each link closed here, so a card showing it can come down. */
export function OpenInvitations({
  scope,
  version,
  onJoined,
  onClosed,
  roleWord,
}: {
  scope: Scope;
  version: number;
  onJoined: () => void;
  onClosed: (inviteId: string) => void;
  /** A role as the surface names it: a repository's reader and maintainer. */
  roleWord: (role: string) => string;
}) {
  const [read, setRead] = useState<OpenInvite[]>([]);
  // Links closed from here: a read begun before the cancel can still list them, and a closed
  // link never opens again.
  const [closed, setClosed] = useState<ReadonlySet<string>>(new Set());
  const rows = read.filter((r) => !closed.has(r.invite_id));
  const [cut, setCut] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reads, setReads] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    listInvites(scope)
      .then((r) => {
        if (!live) return;
        setRead(r.rows);
        setCut(r.truncated);
        setError(null);
      })
      .catch((e: unknown) => live && setError(errorLine(e, { read: true })));
    return () => {
      live = false;
    };
  }, [scope.org, scope.namespace, version, reads]);
  // A line, not a second error state: the dialog's own list says it failed too in an outage.
  const failed = error !== null && (
    <div role="alert" className="mb-2 flex items-center gap-2 text-xs text-text-muted">
      <span className="min-w-0 flex-1">{`Couldn't ${rows.length ? "refresh" : "load"} the invitations: ${error}`}</span>
      <Button
        type="secondary"
        htmlType="button"
        aria-label="Retry loading the invitations"
        onClick={() => setReads((n) => n + 1)}
      >
        Retry
      </Button>
    </div>
  );
  if (rows.length === 0 && !failed && !cut) return null;

  const cancel = async (row: OpenInvite) => {
    setBusy(row.invite_id);
    try {
      const out = await cancelInvite(scope, row.invite_id);
      setClosed((ids) => new Set(ids).add(row.invite_id));
      onClosed(row.invite_id);
      if (!out.cancelled) {
        // Accepted, cancelled elsewhere or expired between the read and the click: the
        // person may be in.
        toast(`The invitation to ${row.email} was already used, cancelled or expired`, "info");
        onJoined();
      }
    } catch (e) {
      toastError("Couldn't cancel the invitation", e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <section aria-label="Open invitations" className="mb-4">
      {failed}
      {rows.length > 0 && (
        <>
          <div className="mb-2 text-xs font-medium text-text-muted">{`Invited (${fmtInt(rows.length)})`}</div>
          <ul className="space-y-1">
            {rows.map((r) => (
              <li key={r.invite_id} className="flex items-center gap-2 text-sm">
                <span className="min-w-0 flex-1 truncate">{r.email}</span>
                <span className="text-xs text-text-muted">
                  {r.stopped
                    ? `stopped: made by ${subjectLabel(r.created_by, scope.org)}, and admits nobody now`
                    : `${roleWord(r.role)}, by ${subjectLabel(r.created_by, scope.org)}, until ${listTimeTitle(r.expires_at)}`}
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  loading={busy === r.invite_id}
                  aria-label={`Cancel the invitation to ${r.email}`}
                  onClick={() => void cancel(r)}
                >
                  Cancel
                </Button>
              </li>
            ))}
          </ul>
        </>
      )}
      {/* Even with no row shown: the newest read can all hold roles this build does not know. */}
      {cut && (
        <p className="mt-1 text-xs text-text-muted">{`Only the newest ${fmtInt(INVITES_READ)} invitations were read.`}</p>
      )}
    </section>
  );
}
