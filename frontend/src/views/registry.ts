// The view chunks by name. React.lazy in App.tsx loads a view through its loader here the
// first time the view renders, which is after whoami and list_mine; boot calls the same
// loader for the view the URL names before any network answer arrives, so a deep link does
// not pay that chain and then the chunk. One import() per view: each carries the list of
// chunks its view loads, which the entry chunk would hold a second time for a second import().
import type { View } from "../lib/state";

export const VIEW_LOADERS = {
  memories: () => import("./Recent"),
  recall: () => import("./RecallLab"),
  "copy-rules": () => import("./CopyRules"),
  profile: () => import("./Profile"),
  knowledge: () => import("./Documents"),
  skills: () => import("./Skills"),
  sharing: () => import("./Sharing"),
  sessions: () => import("./Conversations"),
  runs: () => import("./Runs"),
  graph: () => import("./Graph"),
  browse: () => import("./Browse"),
  code: () => import("./Code"),
  tasks: () => import("./Tasks"),
  setup: () => import("./Setup"),
  "connected-accounts": () => import("./ConnectedAccounts"),
  "worker-connect": () => import("./WorkerConnectCallback"),
  "admin:review_queue": () => import("./admin/ReviewQueue"),
  "admin:health": () => import("./admin/Health"),
  "admin:guardrails": () => import("./admin/Blacklist"),
  "admin:policies": () => import("./admin/Policies"),
  "admin:legal_holds": () => import("./admin/LegalHolds"),
  "admin:suites": () => import("./admin/Suites"),
  "admin:activity": () => import("./admin/Audit"),
  "admin:usage": () => import("./admin/Spending"),
  "admin:agents": () => import("./admin/Agents"),
  "admin:users": () => import("./admin/Users"),
  "admin:orgs": () => import("./admin/Orgs"),
  "admin:settings": () => import("./admin/DeploymentSettings"),
  "admin:transfers": () => import("./admin/Transfers"),
} satisfies Record<View, () => Promise<unknown>>;

/** Start loading a view's chunk; failures are the lazy boundary's to report. */
export function preloadView(view: View | null | undefined): void {
  if (!view) return;
  const load = VIEW_LOADERS[view];
  if (load)
    void load().catch(() => {
      /* the Suspense boundary surfaces a failed chunk */
    });
}
