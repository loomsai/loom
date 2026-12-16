-- The task inbox that receives a namespace's weekly reminder
-- (docs/architecture/stewardship.md).
--
-- loom.namespaces.reminder_inbox: the name of a task inbox the namespace owns, or ''
-- for a namespace with no reminder. It holds an inbox name, never content.
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS reminder_inbox String DEFAULT '';
