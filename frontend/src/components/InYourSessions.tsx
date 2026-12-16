import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { docsText } from "../lib/docsText";
import { Tip } from "./ui/Tooltip";
import { humanizeError } from "../lib/errorWords";

/** What a namespace's or a collection's row says of its take-up: `in_sessions` from
 *  `namespace.list_mine` or `collection.list`, and whether a client token inherits it. */
export interface SessionsEntry {
  in_sessions?: boolean | null;
  inherited?: boolean;
}

/** Whether a namespace (`memory`) or a collection (`documents`) reaches the caller's agent
 *  sessions, with the act that takes it up. Nothing for a row that states nothing (`null`,
 *  no field, no row). A namespace a token inherits is taken up by the person who made the
 *  token, so that row offers no action. */
export function InYourSessions({
  entry,
  kind = "memory",
  onTakeUp,
}: {
  entry: SessionsEntry | undefined;
  kind?: "memory" | "documents";
  onTakeUp: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!entry || entry.in_sessions == null) return null;
  if (entry.in_sessions) {
    if (kind === "documents") {
      return <p className="mt-1 text-xs text-text-muted">{docsText("ui.sessions.documents_taken")}</p>;
    }
    return (
      <div className="mt-1 text-xs text-text-muted">
        <p>{docsText("ui.sessions.memory_taken")}</p>
        <p>{docsText("ui.sessions.memory_plugins")}</p>
      </div>
    );
  }
  if (entry.inherited) {
    return <p className="mt-1 text-xs text-text-muted">{docsText("ui.sessions.inherited")}</p>;
  }
  const takeUp = () => {
    setBusy(true);
    setError(null);
    onTakeUp()
      .catch((e) => setError(humanizeError(e, { bare: true })))
      .finally(() => setBusy(false));
  };
  const hint = docsText(
    kind === "documents" ? "ui.sessions.take_up_hint_documents" : "ui.sessions.take_up_hint_memory",
  );
  return (
    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-muted">
      <span>{docsText("ui.sessions.not_taken")}</span>
      <Tip content={hint}>
        <Button type="secondary" htmlType="button" loading={busy} onClick={takeUp}>
          {docsText("ui.sessions.take_up")}
        </Button>
      </Tip>
      {error && <span role="alert">{docsText("ui.sessions.take_up_failed", { error })}</span>}
    </div>
  );
}
