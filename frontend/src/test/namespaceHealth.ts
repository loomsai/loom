/** The fields of an empty answer to each read the namespace's memory report draws
 *  (memory.health, calibration.get, memory.extraction_status, memory.user_corrections.list),
 *  for a test that answers every fetch with one body. */
export const EMPTY_NAMESPACE_HEALTH = {
  live: 0,
  recalled_ever: 0,
  silent_share: 0,
  silent_after_days: 30,
  silent_older: 0,
  staleness: { expiring_7d: 0 },
  noise_floor: 0,
  abstain_threshold: 0,
  conflict_threshold: 0,
  duplicate_threshold: 0,
  batches: [],
  pending: 0,
  failed: 0,
  events: [],
};
