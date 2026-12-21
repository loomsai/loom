import type { ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { HiddenPassage } from "../../api";
import { Unavailable } from "../ui";

// Served to agents, labelled: never hidden text a person shows or hides.
const LABELLED = new Set(["hidden_slide", "hidden_sheet"]);
// A held secret's placeholder: never served, and no person shows it to agents.
const HELD = "secret_held";

/** Above a document whose original hid text: the passages and where they are, and for a
 *  person who can write there the buttons that choose which ones agents read. `onChoose`
 *  sends the passages agents read (`knowledge.update_metadata hidden_visible`). */
export function HiddenTextBanner({
  passages,
  reviewedBy = "",
  newSinceReview = false,
  writeReason,
  busy = false,
  onChoose,
}: {
  passages: HiddenPassage[];
  /** Who last chose which passages agents read; empty when nobody has. */
  reviewedBy?: string;
  newSinceReview?: boolean;
  /** Why the reader cannot change the choice; null when they can. */
  writeReason: string | null;
  busy?: boolean;
  onChoose: (visible: string[] | "all_current") => void;
}): ReactNode {
  const held = passages.filter((p) => p.reason === HELD).length;
  const hidden = passages.filter((p) => !LABELLED.has(p.reason) && p.reason !== HELD);
  if (!hidden.length && !held) return null;
  const shown = hidden.filter((p) => !p.excluded).map((p) => p.passage_sha256);
  const toggle = (p: HiddenPassage) =>
    onChoose(p.excluded ? [...shown, p.passage_sha256] : shown.filter((s) => s !== p.passage_sha256));
  return (
    <section aria-label="Hidden text" className="rounded border border-border bg-surface-2 px-3 py-2 text-xs">
      {held > 0 && (
        <p className="text-text">
          {held === 1 ? "1 secret is" : `${held} secrets are`} held apart behind a placeholder. Agents never read a held
          secret.
        </p>
      )}
      {hidden.length > 0 && (
        <p className="text-text">
          {hidden.length === 1 ? "1 passage was" : `${hidden.length} passages were`} hidden in the original. Agents
          don't read a passage unless it is shown to them.
        </p>
      )}
      {newSinceReview && (
        <p className="mt-1 text-text">New hidden text arrived since {reviewedBy || "a person"} reviewed this.</p>
      )}
      {reviewedBy && !newSinceReview && <p className="mt-1 text-text-muted">Reviewed by {reviewedBy}.</p>}
      {hidden.length > 0 && (
        <>
          <ul className="mt-2 flex flex-col gap-1">
            {hidden.map((p) => (
              // Two passages of one text share a hash: the offset tells them apart.
              <li key={`${p.passage_sha256}:${p.start}`} className="flex items-center justify-between gap-2">
                <span>
                  {p.label.replace(/^\[|\]$/g, "")}
                  {p.place && ` (${p.place})`}
                  {!p.excluded && <span className="text-text-muted">: shown to agents</span>}
                </span>
                <Unavailable reason={writeReason}>
                  <Button
                    type="secondary"
                    htmlType="button"
                    disabled={busy}
                    onClick={() => toggle(p)}
                    label={p.excluded ? "Show to agents" : "Hide from agents"}
                  />
                </Unavailable>
              </li>
            ))}
          </ul>
          <div className="mt-2 flex gap-2">
            <Unavailable reason={writeReason}>
              <Button
                type="secondary"
                htmlType="button"
                disabled={busy || shown.length === hidden.length}
                onClick={() => onChoose("all_current")}
                label="Show all to agents"
              />
            </Unavailable>
            <Unavailable reason={writeReason}>
              <Button
                type="secondary"
                htmlType="button"
                disabled={busy || !shown.length}
                onClick={() => onChoose([])}
                label="Reset"
              />
            </Unavailable>
          </div>
        </>
      )}
    </section>
  );
}
