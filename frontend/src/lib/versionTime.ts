/** The ISO time a memory version was written: a version is its stored row's write time in
 *  epoch nanoseconds, decimal text above 2^53. Null for text that is not digits or a number
 *  outside the range a write time falls in (the server's own bounds, 2001 to 2096). Its own
 *  module: only the run detail and the Reports tab read it, so the shell's chunk does not
 *  carry it. */
export function versionTime(version: string): string | null {
  if (!/^\d{1,20}$/.test(version)) return null;
  const ns = BigInt(version);
  if (ns < 10n ** 18n || ns >= 4n * 10n ** 18n) return null;
  return new Date(Number(ns / 1_000_000n)).toISOString();
}
