import type { WhoAmI } from "../../api";
import { hasOrgAdminClaim, hasPlatformAdminClaim } from "../../lib/role";

/** The tabs a namespace's or a collection's settings open on. */
export type SettingsTab = "general" | "answers" | "governance" | "vector_search";

/** Each tab's name. */
export const SETTINGS_TAB_TITLE: Record<SettingsTab, string> = {
  general: "General",
  answers: "Answers",
  governance: "Governance",
  vector_search: "Vector search",
};

/** What the settings are of: a namespace, or a collection under its `col-` namespace. */
export type SettingsSubject =
  | { kind: "namespace"; org: string; namespace: string }
  | { kind: "collection"; org: string; collection: string; address: string };

/** The tabs the subject's settings show this caller: every tab for one who manages it, a
 *  repository's namespace included; none below that, where the settings are one pane. */
export function tabsShown(_subject: SettingsSubject, canManage: boolean): SettingsTab[] {
  return canManage ? ["general", "answers", "governance", "vector_search"] : [];
}

/** Below admin: the sections shown read-only, stacked under one another with no tab bar.
 *  General holds the fields, locked; Vector search the namespace's method and the state of
 *  its index, with no change control. */
export function readOnlySections(_subject: SettingsSubject, canManage: boolean): SettingsTab[] {
  return canManage ? [] : ["general", "vector_search"];
}

/** Whether the fields only an org's administrators set show: for an org admin or a
 *  platform admin. The tabs render only for the subject's admins (`tabsShown`), so on a
 *  collection this is a collection admin who is also an org admin, or a platform admin. */
export function orgAdminFieldsShown(whoami: WhoAmI | null): boolean {
  return hasPlatformAdminClaim(whoami) || hasOrgAdminClaim(whoami);
}

/** Whether the server returned `field`: a server a release behind omits a field it does
 *  not serve, and its control is read-only. */
export const fieldServed = <T extends object>(info: T | null, field: keyof T): boolean => !!info && field in info;

/** Why a control of a field the server did not return is read-only. */
export const NOT_SERVED = "This server does not serve this setting yet.";

/** What a tab no setting fills yet says. */
export const NOTHING_TO_SET = "Nothing to set here yet.";
