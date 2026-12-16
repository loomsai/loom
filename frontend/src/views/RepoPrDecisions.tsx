/**
 * A repository's PR decision switches, in its card's Settings: the group **Decisions and
 * pull requests**. The server sends `pr_decisions` only to a caller that
 * `code.repo.set_pr_decisions` admits on the trunk, and that answer alone opens Settings
 * for it, so only a maintainer sees the group.
 *
 * The offers switch saves at once (`code.repo.set_pr_decisions`), with its effect sentence
 * under it as its description. The repositories listing serves the switch from a cached
 * status, so the card keeps what a save stored, with the time the answer names, and passes
 * it in `entry` over a row set before that time, through a fold. A refusal is shown under
 * the group and the switch shows `entry` again; either way the switch keeps the focus. The
 * Review line counts the undecided decisions read back from merged PRs and links them on
 * the trunk's Memories page.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { Switch } from "@clickhouse/click-ui/Switch";
import { setCodePrDecisions, type CodeRepoPrDecisions } from "../api";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { docsCount, docsText } from "../lib/docsText";
import { humanizeError } from "../lib/errorWords";
import { navigationHref } from "../lib/state";

const GROUP = "Decisions and pull requests";
const OFFERS = "Decisions blocks in PR descriptions";
// The Memories page's address keys for the trunk's undecided decisions from merged PRs.
const REVIEW_QUERY = { stage: "proposed", tag: "source-kind:pr_description" };

/** The switches as the op stored them, and when. */
export type StoredSwitches = Pick<CodeRepoPrDecisions, "offers" | "set_at">;

export function RepoPrDecisions({
  org,
  repo,
  entry,
  busy,
  onSaved,
}: {
  org: string;
  repo: string;
  entry: CodeRepoPrDecisions;
  /** Another write of the card is out. */
  busy: boolean;
  /** The op stored the switches. */
  onSaved: (stored: StoredSwitches) => void;
}) {
  // The value being saved.
  const [pending, setPending] = useState<boolean | null>(null);
  const [error, setError] = useState("");
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  // The save ended: read after the commit that clears `pending`, which enables the switch.
  const justStored = useRef(false);
  const saving = pending !== null;
  useEffect(() => {
    if (saving || !justStored.current) return;
    justStored.current = false;
    // Lost: on nothing, on the body, or on a disabled control. A focus the person moved to
    // an enabled control while the save ran stays there.
    const active = document.activeElement;
    if (!active || active === document.body || active.matches(":disabled")) toggle.current?.focus();
  }, [saving]);

  const save = async (offers: boolean) => {
    setPending(offers);
    setError("");
    try {
      const out = await setCodePrDecisions(org, entry.namespace, { offers });
      toast(`Decisions blocks are ${out.offers ? "on" : "off"} for ${repo}`, "ok");
      onSaved({ offers: out.offers, set_at: out.set_at });
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      justStored.current = true;
      setPending(null);
    }
  };

  return (
    <fieldset aria-busy={saving || undefined} className="m-0 min-w-0 space-y-2 border-0 p-0">
      <legend className="mb-1.5 block p-0 text-sm font-semibold">{GROUP}</legend>
      <Switch
        ref={toggle}
        checked={pending ?? entry.offers}
        onCheckedChange={(on) => void save(on === true)}
        disabled={busy || saving}
        aria-describedby={`${id}-offers`}
        label={OFFERS}
        orientation="horizontal"
        dir="start"
      />
      <p id={`${id}-offers`} className="text-xs text-text-muted">
        {entry.effects.offers}
      </p>
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {entry.undecided !== 0 && (
        <p className="text-xs">
          {entry.undecided === null
            ? docsText("ui.repo.pr_undecided_unread")
            : docsCount("ui.repo.pr_undecided", entry.undecided)}
          <Link href={navigationHref("memories", REVIEW_QUERY, entry.namespace)} size="sm">
            {docsText("ui.repo.review")}
          </Link>
        </p>
      )}
    </fieldset>
  );
}
