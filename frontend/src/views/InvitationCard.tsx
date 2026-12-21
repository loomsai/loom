import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { setSavedNamespace } from "../api";
import { acceptInvite } from "../api/invites";
import { Alert } from "../components/ui";
import { toast } from "../components/Toast";
import {
  dropInviteLink as drop,
  type InviteLink,
  type Keeper,
  keptInviteLink,
  takeInviteLink,
} from "../lib/inviteLink";
import { asSentence, humanizeError } from "../lib/errorWords";
import { sentenceCase } from "../lib/format";
import { ApiError } from "../lib/errors";
import { isCollectionName, isReferenceKind, NAMESPACE_NAME, roleWord } from "../lib/namespace";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";

// Letters, digits, `_` and `-`, up to 128: an org as people name one, never a sentence or,
// with no dot, a host to sign in at.
const ORG_WORD = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;

/** The person signed in, for whom this tab keeps a link it takes. */
function person(): Keeper {
  const s = useStore.getState();
  return { subject: s.whoami?.subject ?? "", org: s.identity?.org ?? "" };
}

function stashed(): InviteLink | null {
  // An address opened signed in, or after a password sign-in, still carries it.
  return takeInviteLink(person()) ?? keptInviteLink(person());
}

/** What a joined place is called: a collection by its title, which its new member now reads
 *  (`collection.list`, read afresh), else, or when the read fails, by its address. */
async function joinedName(org: string, namespace: string): Promise<string> {
  if (!isCollectionName(namespace)) return namespace;
  try {
    const places = await import("../lib/collectionPlaces");
    places.invalidateSharedCollections();
    return places.collectionTitleOf(namespace, (await places.sharedCollections(org)).collections, null);
  } catch {
    return namespace;
  }
}

/** The invitation link this tab opened, for the signed-in person to accept. */
export function InvitationCard() {
  const [link, setLink] = useState(stashed);
  // Each keyed by the link's secret: an answer about one link says nothing of one pasted since.
  const [error, setError] = useState<{ secret: string; text: string } | null>(null);
  // The server refused the link: RESOURCE_NOT_FOUND when it admits nobody now (used,
  // cancelled, expired, its namespace deleted or its maker no longer behind it),
  // VALIDATION_FAILED when this account cannot accept it. Only Close is left, until the link
  // is opened again: one that admits again later gets Accept back.
  const [refusedSecret, setRefusedSecret] = useState<string | null>(null);
  const [busySecret, setBusySecret] = useState<string | null>(null);
  // Links with an accept in flight, read before a render: a second press of Accept sends
  // nothing, since the server answers it before the first's grant is in place.
  const inFlight = useRef(new Set<string>());
  // The link on screen now, read after an accept's answer: one pasted meanwhile, or the card
  // put away with Not now, keeps the page.
  const shown = useRef(link);
  useLayoutEffect(() => {
    shown.current = link;
  }, [link]);
  const identity = useStore((s) => s.identity);
  const setIdentity = useStore((s) => s.setIdentity);
  const navigate = useStore((s) => s.navigate);
  // A link pasted into a tab already on this page changes only the fragment. Only a link
  // the address carries now: one Not now set aside stays aside.
  useEffect(() => {
    const opened = () => {
      const next = takeInviteLink(person());
      if (!next) return;
      setLink(next);
      setRefusedSecret(null);
      setError(null);
    };
    window.addEventListener("hashchange", opened);
    return () => window.removeEventListener("hashchange", opened);
  }, []);
  if (!link) return null;

  const refused = refusedSecret === link.secret;
  const shownError = error?.secret === link.secret ? error.text : null;
  // A link to another org is accepted only signed in there: the server refuses it here.
  const elsewhere = Boolean(identity && identity.org !== link.org);
  // Printed before the server reads the link, which anyone can make up, so only a value in a
  // name's shape is, never free text: a namespace in the shape the server gives names, as in
  // the invitation email, and an org, which has no such shape, as one word. The link still opens.
  const namespace = NAMESPACE_NAME.test(link.namespace) ? link.namespace : null;
  const org = ORG_WORD.test(link.org) ? link.org : null;
  const close = () => {
    drop(link.secret);
    setLink(null);
  };
  const accept = async () => {
    const current = link;
    if (inFlight.current.has(current.secret)) return;
    inFlight.current.add(current.secret);
    setBusySecret(current.secret);
    setError(null);
    try {
      const out = await acceptInvite(current, current.secret);
      const onScreen = shown.current?.secret === current.secret;
      drop(current.secret);
      setLink((s) => (s?.secret === current.secret ? null : s));
      const role = roleWord(out.kind, out.role);
      void joinedName(current.org, out.namespace).then((name) => toast(`Joined ${name} as ${role}`, "ok"));
      invalidateShared("mine:");
      if (!onScreen) return;
      // A collection, repository or tracker opens where a notice links it; any other becomes the
      // namespace in use and the saved pick (a tracker is in use for its board, never saved).
      if (isCollectionName(out.namespace)) navigate("knowledge", { query: { collection: out.namespace } });
      else if (out.kind === "code") navigate("code", { query: { repo: out.namespace } });
      else if (identity && identity.org === current.org) {
        setIdentity({ ...identity, namespace: out.namespace });
        if (isReferenceKind(out.kind)) navigate("graph", { query: { mode: "patterns" } });
        else setSavedNamespace(out.namespace);
      }
    } catch (e) {
      // Only the server's refusal of the link drops it: an ended session, a rate limit or a
      // replica that does not serve the op yet keeps it for a retry.
      const refusal =
        e instanceof ApiError && (e.code === "RESOURCE_NOT_FOUND" || e.code === "VALIDATION_FAILED") ? e : null;
      if (refusal) {
        drop(current.secret);
        setRefusedSecret(current.secret);
      }
      // The server's words say why this link is refused; a generic "not found" lead-in before
      // them would say it may have been deleted. The accept refusals start with a common word,
      // never a name, so the sentence takes a capital.
      const said = refusal?.serverMessage.trim();
      const text = said ? sentenceCase(asSentence(said)) : humanizeError(e);
      setError({ secret: current.secret, text });
    } finally {
      // The card stays mounted after an accept, and the next pasted link reuses it.
      inFlight.current.delete(current.secret);
      setBusySecret((s) => (s === current.secret ? null : s));
    }
  };

  return (
    <section aria-label="Invitation" className="mb-4 max-w-2xl space-y-3 rounded-xl border border-border p-4">
      <p className="text-sm">
        You're invited to {namespace ? <code className="code-inline">{namespace}</code> : "a namespace"}
        {elsewhere ? ` in ${org ?? "another org"}. Sign in to ${org ?? "that org"} to accept it.` : "."}
        {elsewhere ? "" : " Accepting gives the account you're signed in as the role the invitation names."}
      </p>
      {shownError && <Alert state="danger" size="small" text={shownError} />}
      <div className="flex justify-end gap-2">
        {/* Not now keeps the link in this tab, so the card is back on the next visit. */}
        <Button type="secondary" htmlType="button" onClick={refused || elsewhere ? close : () => setLink(null)}>
          {refused || elsewhere ? "Close" : "Not now"}
        </Button>
        {!refused && !elsewhere && (
          <Button type="primary" htmlType="button" loading={busySecret === link.secret} onClick={() => void accept()}>
            Accept invitation
          </Button>
        )}
      </div>
    </section>
  );
}
