import { useState } from "react";
import type { NamespaceInfo } from "../../api";
import { toast } from "../../components/Toast";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { NotAppliedError } from "../../lib/notApplied";
import { RefusalLine } from "./DryRunConfirm";
import { FieldControl } from "./FieldControl";
import {
  type Hold,
  isTextRow,
  rereadFailedLine,
  saveFields,
  SETTING_FIELDS,
  type SettingValues,
  sentValue,
  storedText,
} from "./fields";
import { NotServed } from "./NotServed";
import { fieldServed, type SettingsSubject, type SettingsTab } from "./tabs";

const unheld: Hold = (run) => run();

/**
 * The `SETTING_FIELDS` rows of one tab, for a namespace or a collection. A date or list row
 * is edited in place, and Save changes sends every changed one in one call; a row that is a dry run
 * first saves through its own control. A row whose field the server did not return renders
 * disabled and says why. After a save the subject is read again, a field the server did not
 * apply keeps its draft, and the others show what is stored. When that read fails, every
 * draft stays, since the rows would show the settings read before the save, and a line says so.
 * A save the server refused outright stored nothing: its drafts stay, and nothing is read.
 */
export function SettingRows({
  tab,
  subject,
  info,
  admin,
  locked,
  reread,
  hold = unheld,
}: {
  tab: SettingsTab;
  subject: SettingsSubject;
  info: NamespaceInfo;
  /** The caller administers the subject; false for the owner completing a namespace's
   *  registration, to whom a row only an admin reads says so, locked. */
  admin: boolean;
  /** Every control is locked: the caller cannot change the settings, or a save is out. */
  locked: boolean;
  /** Reads the subject's settings again, after a save, and answers them. */
  reread: () => Promise<NamespaceInfo | null>;
  /** Each save runs under it. A namespace's dialog passes its lock: `namespace.register`
   *  sends back every setting it read, so a save that overlapped another control's could
   *  undo it. `collection.settings_set` changes only what it is sent, and needs none. */
  hold?: Hold;
}) {
  const rows = SETTING_FIELDS.filter((f) => f.tab === tab);
  const [drafts, setDrafts] = useState<Readonly<Record<string, string>>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [unread, setUnread] = useState<string | null>(null);
  const changed = rows.filter(
    (f) => isTextRow(f) && drafts[f.name] !== undefined && drafts[f.name] !== storedText(f, info),
  );

  const saveChanged = async () => {
    let kept: readonly string[] = [];
    try {
      await saveFields(
        subject,
        changed.reduce<SettingValues>((values, f) => ({ ...values, ...sentValue(f, drafts[f.name] ?? "") }), {}),
      );
    } catch (e) {
      setError(e);
      if (!(e instanceof NotAppliedError)) return;
      // A field the server did not apply keeps its draft; one it applied is stored.
      kept = e.fields;
    }
    try {
      await reread();
      setDrafts((held) => Object.fromEntries(Object.entries(held).filter(([name]) => kept.includes(name))));
      if (!kept.length) toast("Settings saved", "ok");
    } catch (e) {
      if (changed.some((f) => !kept.includes(f.name))) setUnread(rereadFailedLine(e));
    }
  };
  const save = async () => {
    // Another save in the dialog is out: a namespace save sent now could undo it.
    if (locked) return;
    setBusy(true);
    setError(null);
    setUnread(null);
    await hold(saveChanged).finally(() => setBusy(false));
  };

  return (
    <div className="space-y-4">
      {rows.map((f) => (
        <div key={f.name}>
          <FieldControl
            field={f}
            subject={subject}
            info={info}
            admin={admin}
            disabled={locked || busy || !fieldServed(info, f.name)}
            text={drafts[f.name] ?? storedText(f, info)}
            edit={(text) => setDrafts((held) => ({ ...held, [f.name]: text }))}
            reread={reread}
            hold={hold}
          />
          <NotServed info={info} field={f.name} />
        </div>
      ))}
      {changed.length > 0 && (
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={locked || undefined}
          onClick={() => void save()}
        >
          Save changes
        </BusyButton>
      )}
      {error !== null && <RefusalLine error={error} subject={subject} />}
      {unread && <Alert role="status" state="warning" text={unread} />}
    </div>
  );
}
