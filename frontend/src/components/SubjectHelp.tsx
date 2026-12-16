import { isAuthDisabled } from "../api";

/** What a spelling in an add field reaches: a person through `grants.invite`, the others
 * through `grants.create`; a collection also takes a group, an agent and everyone. */
export function SubjectHelp({ id, collection = false }: { id: string; collection?: boolean }) {
  return (
    <p id={id} className="text-xs text-text-muted">
      {isAuthDisabled()
        ? "Sign-in is off on this server, so a login handle that owns an active namespace or holds a live grant is granted under its stored spelling, an email verified for an account under that account's handle, and any other handle or email as typed."
        : "A login handle is the name a person signs in with, shown in their account menu under Signed in as. An email is granted at once only when it is verified for an account; any other email gets an invitation link, and whoever opens it signed in joins. When this server sends mail, it emails only an address an account of this org signs in with, whatever its domain. Where sign-in is single sign-on only, the email is granted instead."}{" "}
      A service account is <code className="code-inline text-xs">sa:&lt;name&gt;</code>
      {collection ? (
        <>
          , a group <code className="code-inline text-xs">group:&lt;id&gt;</code>, an agent{" "}
          <code className="code-inline text-xs">agent:&lt;id&gt;</code> and everyone in the org{" "}
          <code className="code-inline text-xs">everyone</code>.
        </>
      ) : (
        "."
      )}
    </p>
  );
}
