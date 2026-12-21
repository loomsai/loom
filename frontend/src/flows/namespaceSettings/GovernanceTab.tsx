import type { NamespaceInfo } from "../../api";
import type { Hold } from "./fields";
import { SettingRows } from "./SettingRows";
import { NOTHING_TO_SET, type SettingsSubject } from "./tabs";

/** The rules the place's content is kept under: the Governance rows of `SETTING_FIELDS`. A
 *  repository's code index holds no meeting to govern here. */
export function GovernanceTab({
  subject,
  info,
  admin,
  locked,
  reread,
  hold,
  repository = false,
}: {
  subject: SettingsSubject;
  info: NamespaceInfo;
  /** The caller administers the namespace: only an admin reads and changes its opt-out list. */
  admin: boolean;
  locked: boolean;
  reread: () => Promise<NamespaceInfo | null>;
  /** Each save runs under it: a namespace's dialog's lock. */
  hold: Hold;
  repository?: boolean;
}) {
  if (repository) return <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>;
  return (
    <SettingRows
      tab="governance"
      subject={subject}
      info={info}
      admin={admin}
      locked={locked}
      reread={reread}
      hold={hold}
    />
  );
}
