import { Button } from "@clickhouse/click-ui/Button";
import { AGENT_USE_DEFAULT_DAYS } from "../../api/agentUse";
import { EmptyState } from "../../components/EmptyState";
import { focusInMain } from "../../components/ui/ListState";

/** What the Agent use tab and its session list draw for a read past the server's budget, in place of
 *  an error: the server's advice names the tab's own filters, so the state offers the shorter window
 *  and Retry. An alert, as ListState's error is: it replaces the skeleton or answers a Retry. */
export function TooMuchActivity({
  days,
  onDays,
  onRetry,
}: {
  days: number;
  onDays: (days: number) => void;
  onRetry: () => void;
}) {
  return (
    <div role="alert">
      <EmptyState
        icon="history"
        title="Too much activity to report in time"
        description="Choose a shorter window, one branch or one client."
        actions={
          <>
            {days > AGENT_USE_DEFAULT_DAYS && (
              <Button type="secondary" htmlType="button" onClick={() => onDays(AGENT_USE_DEFAULT_DAYS)}>
                {`Last ${AGENT_USE_DEFAULT_DAYS} days`}
              </Button>
            )}
            <Button
              type="empty"
              htmlType="button"
              onClick={() => {
                // Retry leaves with this state: focus goes to the page's heading, as ListState's does.
                focusInMain(null);
                onRetry();
              }}
            >
              Retry
            </Button>
          </>
        }
      />
    </div>
  );
}
