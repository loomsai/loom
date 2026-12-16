import type { MouseEvent, ReactNode } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { isModifiedClick } from "../lib/graphLink";
import { navigationHref, useStore } from "../lib/state";

/** A link to the Skills page from another page: a plain click opens it here, a modified
 *  one (a new tab or window) is the browser's. */
export function SkillsLink({ children }: { children: ReactNode }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <Link
      href={navigationHref("skills", {})}
      size="sm"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate("skills", { query: {} });
      }}
    >
      {children}
    </Link>
  );
}
