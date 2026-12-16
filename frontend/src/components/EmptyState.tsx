import type { ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Summary } from "./ui/Summary";

interface EmptyStateProps {
  icon: IconName;
  title: string;
  description?: string;
  /** The one action; `secondary` where it is not the surface's primary (an error's Retry). */
  action?: { label: string; onClick: () => void; type?: "primary" | "secondary" };
  /** Controls that own their own state (a button with the dialog it opens), after `action`
   *  in the same row: secondary where `action` is the primary. */
  actions?: ReactNode;
  /** More of how the list fills, in the same plain words, behind a closed "How it works"
   *  disclosure, so the description stays short. */
  details?: ReactNode;
  /** A line under the description (an error's request id). */
  children?: ReactNode;
}

/** Click UI has no empty state; this is Loom's, built from its parts: a muted icon tile,
 *  a product title (600 16 px), muted copy and one primary action. */
export function EmptyState({ icon, title, description, action, actions, details, children }: EmptyStateProps) {
  return (
    <div className="flex flex-col items-center justify-center px-4 py-10 text-center sm:px-6 sm:py-14">
      <div className="mb-4 grid size-11 place-items-center rounded-md border border-border bg-surface-2 text-text-muted">
        <Icon name={icon} size="lg" aria-hidden="true" />
      </div>
      <h2 className="text-text">{title}</h2>
      {description && <p className="mt-2 max-w-md text-sm text-text-muted">{description}</p>}
      {children}
      {details && (
        <details className="mt-4 max-w-md">
          <Summary className="empty-state-summary justify-center">How it works</Summary>
          <div className="mt-2 text-left text-sm text-text-muted">{details}</div>
        </details>
      )}
      {(action || actions) && (
        <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
          {action && (
            <Button type={action.type ?? "primary"} htmlType="button" onClick={action.onClick}>
              {action.label}
            </Button>
          )}
          {actions}
        </div>
      )}
    </div>
  );
}
