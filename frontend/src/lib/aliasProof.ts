// Leaving the page for an alias proof, in a module of its own so a test can stand in for it
// (jsdom performs no navigation) and so the dashboard's first load carries none of it.

/** Post an alias proof's ticket to the server's proof page as a top-level form navigation:
 *  the page sends the browser on to the identity provider, which asks to sign in with the
 *  alias. */
export function goToAliasProof(ticket: string): void {
  const form = document.createElement("form");
  form.method = "post";
  form.action = "/oauth/alias-confirm";
  const field = document.createElement("input");
  field.type = "hidden";
  field.name = "ticket";
  field.value = ticket;
  form.appendChild(field);
  document.body.appendChild(form);
  form.submit();
}
