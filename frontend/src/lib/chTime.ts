// Apart from lib/format.ts: the boot's landing rule orders grants by time, and the formatters
// load with the views.

/** A ClickHouse time ("YYYY-MM-DD hh:mm:ss[.fff…]", no zone, so UTC) or an ISO time, as a
 *  Date; null for nothing or anything that is not a time. */
export function parseChTime(s: string | null | undefined): Date | null {
  if (!s) return null;
  let t = s.trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(t)) t += "T00:00:00";
  t = t.replace(/^(\d{4}-\d{2}-\d{2}) (\d)/, "$1T$2");
  // DateTime64(6|9): Date reads three fraction digits at most.
  t = t.replace(/(\.\d{3})\d+/, "$1");
  // No zone: UTC.
  const d = new Date(/[+-]\d{2}:?\d{2}$|Z$/.test(t) ? t : t + "Z");
  return isNaN(d.getTime()) ? null : d;
}
