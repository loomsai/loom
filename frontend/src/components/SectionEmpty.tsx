import type React from "react";

/** The line a drawer section shows when it has nothing to list. */
export function SectionEmpty({ children }: { children: React.ReactNode }) {
  return <div className="text-xs text-text-muted">{children}</div>;
}
