import { Fragment, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { storedToken, type Identity } from "../api";
import { PageContainer } from "../layout/PageContainer";
import { memoryListScope } from "../lib/memoriesSearch";
import { useIdentity, useStore } from "../lib/state";
import { MemoryTabs } from "./MemoryTabs";
import { PageHeader } from "./ui";

/** Memories and Recall search the same rows. Changing the reader discards the
 *  previous results even when no write moved the namespace version. */
export function MemoryReadScope({
  active,
  children,
}: {
  active: "memories" | "recall";
  children: (identity: Identity, fields?: ReactNode) => ReactNode;
}) {
  const identity = useIdentity();
  const token = storedToken();
  const whoami = useStore((s) => s.whoami);
  const { user_id, session_id } = memoryListScope(token, identity, whoami);
  const scope = useMemo(() => ({ ...identity, user_id, session_id }), [identity, user_id, session_id]);
  const list = (listIdentity: Identity, fields?: ReactNode) => {
    // Only a server pin can change user without changing either id in the request.
    const key = JSON.stringify([listIdentity.user_id ?? whoami?.subject, listIdentity.session_id]);
    return <Fragment key={key}>{children(listIdentity, fields)}</Fragment>;
  };
  if (scope.user_id === "" || scope.session_id === "") {
    return (
      <MemoryReadFields key={JSON.stringify([whoami?.subject, scope])} scope={scope} active={active}>
        {list}
      </MemoryReadFields>
    );
  }
  return list(scope);
}

// An unpinned token names no user, and the login session is unrelated to a memory's
// session. Wait for the ids this token requires before mounting either list.
function MemoryReadFields({
  scope,
  active,
  children,
}: {
  scope: Identity;
  active: "memories" | "recall";
  children: (id: Identity, fields: ReactNode) => ReactNode;
}) {
  const [user, setUser] = useState("");
  const [session, setSession] = useState("");
  const [selected, setSelected] = useState<Identity>();
  // The form moves into the list on submit. Give focus to the same control there.
  const focusAfter = useRef("");
  useLayoutEffect(() => {
    if (focusAfter.current) document.getElementById(focusAfter.current)?.focus();
    focusAfter.current = "";
  }, [selected]);
  const valid = (id: string) => !!id.trim() && !["*", "-"].includes(id.trim());
  const ready = (scope.user_id !== "" || valid(user)) && (scope.session_id !== "" || valid(session));
  const fields = (
    <form
      className="mb-3 flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (!ready) return;
        const focused = document.activeElement;
        if (focused && e.currentTarget.contains(focused)) focusAfter.current = focused.id;
        setSelected({
          ...scope,
          user_id: scope.user_id === "" ? user.trim() : scope.user_id,
          session_id: scope.session_id || session.trim(),
        });
      }}
    >
      {scope.user_id === "" && <TextField id="memories-user" label="User id" value={user} onChange={setUser} />}
      {scope.session_id === "" && (
        <TextField id="memories-session" label="Session id" value={session} onChange={setSession} />
      )}
      <Button id="memories-submit" type="secondary" htmlType="submit" disabled={!ready}>
        Show memories
      </Button>
    </form>
  );
  if (selected) return children(selected, fields);
  return (
    <PageContainer>
      <PageHeader title="Memories" description="Your token requires these details to list memories." />
      <MemoryTabs active={active} />
      {fields}
    </PageContainer>
  );
}
