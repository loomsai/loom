import type { ReactNode } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";

/** A `<details>`'s summary as Click UI's small Accordion trigger draws one: its chevron in
 *  place of the browser's marker, turned while the `<details>` is open (`.details-summary`
 *  in styles.css says why it is not the Accordion). */
export function Summary({ className = "", children }: { className?: string; children: ReactNode }) {
  return (
    <summary className={`details-summary ${className}`}>
      <Icon name="chevron-right" size="sm" aria-hidden="true" className="details-chevron" />
      {children}
    </summary>
  );
}
