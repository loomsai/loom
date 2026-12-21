// A strip of a value's end by an index that walks back from it. A pattern
// anchored at the end (`/\/+$/`) is tried again from each character of a run
// that does not end the value, which costs the square of that run; the walk
// reads the end once. This module imports nothing, so a module the code
// hook's entry loads before its deadline timer exists can import it.

const A_SLASH = /\//;

/** `value` without the run of characters `one` matches at its end. `one`
 *  matches one character and carries no `g` or `y` flag: it is tested once
 *  for each character of the run. */
export function withoutTrailing(value, one) {
  let end = value.length;
  while (end > 0 && one.test(value[end - 1])) end--;
  return value.slice(0, end);
}

/** `value` without the slashes at its end. */
export function withoutTrailingSlashes(value) {
  return withoutTrailing(value, A_SLASH);
}
