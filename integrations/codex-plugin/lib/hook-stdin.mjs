// A hook's payload on stdin. No imports: the code hook's entry loads this
// before anything that could fail or hang, and lib/loom-client.mjs reads every
// other hook's payload through it.

const MAX_STDIN_BYTES = 32 * 1024 * 1024;
const WAIT_MS = 1000;

/** Stdin read to its end: "" when it is empty, cannot be read or holds more
 *  than MAX_STDIN_BYTES (an oversized payload is dropped, not parsed). Gives
 *  up waiting after a second with what arrived, so a host that never closes
 *  stdin cannot hold a hook open. */
export function readStdinText() {
  return new Promise((resolve) => {
    const chunks = [];
    let size = 0;
    let settled = false;
    const done = (oversized = false) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      process.stdin.pause();
      resolve(oversized ? "" : Buffer.concat(chunks).toString("utf8"));
    };
    const timer = setTimeout(done, WAIT_MS);
    try {
      process.stdin.on("data", (chunk) => {
        size += chunk.length;
        if (size > MAX_STDIN_BYTES) {
          done(true);
          process.stdin.destroy();
          return;
        }
        chunks.push(chunk);
      });
      process.stdin.on("end", () => done());
      process.stdin.on("error", () => done());
    } catch {
      done();
    }
  });
}

/** The JSON object on stdin, as is: {} when readStdinText gives "", the text
 *  is not JSON, or its value is not an object. Unlike lib/loom-client.mjs's
 *  readStdinJson, it folds no alias field names and sets no request
 *  attribution. */
export async function readStdinObject() {
  try {
    const payload = JSON.parse(await readStdinText());
    return payload && typeof payload === "object" && !Array.isArray(payload) ? payload : {};
  } catch {
    return {};
  }
}
