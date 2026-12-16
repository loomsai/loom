-- Under the Postgres authority, one row per budget warning sent
-- (server/tasks/app/budget_notifications.py): the process whose insert lands sends the
-- warning, and a failed or withdrawn send deletes its row. `event_id` names the org,
-- namespace, inbox, user, cap, warning share and UTC day `day`. A claim deletes the org's
-- rows from before the previous day. No memory content.
CREATE TABLE IF NOT EXISTS loom.budget_warning_claims (
    org text COLLATE "C" NOT NULL,
    day date NOT NULL,
    event_id uuid NOT NULL,
    PRIMARY KEY (org, day, event_id)
);
