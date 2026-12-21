/** The best time of up to three runs of `read`, in milliseconds, so one pause
 *  of the host fails nothing. */
export function bestOfThree(read) {
  let best = Infinity;
  for (let run = 0; run < 3 && best >= 500; run++) {
    const start = performance.now();
    read();
    best = Math.min(best, performance.now() - start);
  }
  return best;
}
