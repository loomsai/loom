// A coding-agent session id as code.session_timeline takes one: ID_RE in
// server/code/domain/clients.py, held equal by tests/unit/test_dashboard_offset_limits.py.
// A module of its own, so the Runs page checks a run's session without the Agent use chunk.
const SESSION_ID_PATTERN = /^[a-zA-Z0-9_.:-]{1,128}$/;

/** Whether the timeline takes `id`; "-", the mark of a call that named no session, is none. */
export const isSessionId = (id: string | null): id is string =>
  id !== null && id !== "-" && SESSION_ID_PATTERN.test(id);
