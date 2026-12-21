// A role matrix for the specs: the same tree rendered once per role, each with the store
// holding that caller's claims and its grant on the namespace, checked, then unmounted.
import type { ReactElement } from "react";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { render, screen } from "./rtl";

/** A caller by what they hold: a grant on the namespace, or an org or platform claim with a
 *  viewer's grant on it. */
export type TestRole = "viewer" | "writer" | "admin" | "org_admin" | "platform_admin";

/** The namespace the matrix grants its roles on. */
export const ROLE_NAMESPACE = "team";

const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: ROLE_NAMESPACE,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** Who `role` is to the store: its whoami and its namespace grants. */
export function roleState(role: TestRole): { whoami: WhoAmI; myNamespaces: MyNamespaceEntry[] } {
  const claim = role === "org_admin" || role === "platform_admin";
  return {
    whoami: { authenticated: true, subject: `${role}@example.com`, org: "dev", roles: claim ? [role] : ["USER"] },
    myNamespaces: [grant(claim ? "viewer" : role)],
  };
}

/** Renders `ui()` once per role in `roles`, in order, and runs `check` against each. */
export async function renderAsRoles(
  ui: () => ReactElement,
  roles: readonly TestRole[],
  check: (role: TestRole, view: typeof screen) => void | Promise<void>,
): Promise<void> {
  for (const role of roles) {
    resetNamespaceRoleCache();
    useStore.setState(roleState(role));
    const { unmount } = render(ui());
    try {
      await check(role, screen);
    } finally {
      unmount();
    }
  }
}
