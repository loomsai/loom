/// <reference types="vite/client" />

/** Click UI's ClickHouse logo module, which its exports map does not expose (vite.config.ts). */
declare module "click-ui-logo-clickhouse" {
  import type { ComponentType, SVGAttributes } from "react";
  const Clickhouse: ComponentType<SVGAttributes<SVGElement> & { theme?: "light" | "dark" }>;
  export default Clickhouse;
}

/** Boot globals the server injects into the dashboard (server/identity/app/dashboard_routes.py). */
interface Window {
  __LOOM_PROXY_AUTH?: boolean;
  __LOOM_AUTH_DISABLED?: boolean;
  /** Whether this page's user makes the decisions of a single-user server only this machine reaches. */
  __LOOM_SINGLE_USER?: boolean;
  __LOOM_SELF_SIGNUP?: boolean;
  /** Whether the assistant panel's chat is set up; missing reads as on. */
  __LOOM_ASSISTANT?: boolean;
  __LOOM_SSO?: boolean;
  /** Whether this host serves `/org/find`, which mails a person the orgs of their email. */
  __LOOM_ORG_FIND?: boolean;
  /** The org of the org host the page is on; '' on the deployment's own host. */
  __LOOM_HOST_ORG?: string;
  __LOOM_DEFAULT_NAMESPACE?: string;
  /** With auth off: the single user's subject and org, the ones every call without a token acts as. */
  __LOOM_AUTH_OFF_SUBJECT?: string;
  __LOOM_AUTH_OFF_ORG?: string;
  /** Whether a page of Loom's own origin asked for this load (`Sec-Fetch-Site`, else the `Referer`). */
  __LOOM_OWN_ORIGIN?: boolean;
}
