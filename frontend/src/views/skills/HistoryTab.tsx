// A skill's history: every act the server recorded on it, newest first, with who, when and
// the note its writer left. A row of a revision the skill still holds sets the older side
// of the Changes tab.
import { Button } from "@clickhouse/click-ui/Button";
import { heldRevisions, type SkillDetail } from "../../api";
import { ListTime } from "../../components/ui";
import { actLabel, authorName } from "./revision";

/** `compared` is the revision Changes compares with the latest one, 0 for the published
 *  one; `onCompare` picks another. */
export function HistoryTab({
  detail,
  compared,
  onCompare,
}: {
  detail: SkillDetail;
  compared: number;
  onCompare: (revision: number) => void;
}) {
  const held = heldRevisions(detail);
  const latest = held.at(-1) ?? 0;
  const acts = [...(detail.history ?? [])].reverse();
  return (
    <ul aria-label="History" className="space-y-2">
      {acts.map((h, i) => (
        <li key={`${h.at}:${h.act}:${h.revision}:${i}`} className="text-sm">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span>
              {actLabel(h.act)} revision {h.revision}
            </span>
            <span className="text-xs text-text-muted">{h.actor ? authorName(h.actor) : "no sign-in"}</span>
            <ListTime time={h.at} quiet className="text-xs text-text-muted" />
            {/* A deleted revision has no text to compare, and the latest is the other side. */}
            {held.includes(h.revision) && h.revision !== latest && (
              <Button
                type="secondary"
                htmlType="button"
                aria-label={`Compare revision ${h.revision} with revision ${latest}`}
                aria-pressed={compared === h.revision}
                onClick={() => onCompare(h.revision)}
              >
                Compare
              </Button>
            )}
          </div>
          {h.note && <p className="m-0 text-xs text-text-muted wrap-anywhere">{h.note}</p>}
        </li>
      ))}
    </ul>
  );
}
