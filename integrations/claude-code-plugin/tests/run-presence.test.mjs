// Whether a session's run shares its presence, and the once notice that tells
// the person who sees it: a run asks for presence only after the notice for
// the server's audience was shown, and the notice and the plugin option name
// every field the server shows.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { compose } from "../lib/attention.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { writeRunFlags } from "../lib/run-flags.mjs";
import {
  PRESENCE_DISCLOSURE,
  presenceFor,
  presenceNotice,
  presenceNoticeKey,
  runPresenceOption,
} from "../lib/run-presence.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(here, "..", "..", "..");
const DISCLOSURE = JSON.parse(
  fs.readFileSync(path.join(ROOT, "tests", "fixtures", "presence_disclosure.json"), "utf8"),
);
const MANIFEST = JSON.parse(fs.readFileSync(path.join(here, "..", ".claude-plugin", "plugin.json"), "utf8"));
const URL_ = "http://loom.test";
const REPO = repoIdentity("https://github.com/acme/billing.git");
const SCOPE = { org: "acme", namespace: "dev", repo: REPO };

function dirs(t) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-run-presence-"));
  const durable = path.join(tmp, "state");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  return { tmp, durable };
}

/** Show the notice for `scope` as a session start does, through compose. */
function shown(scope, where) {
  const notice = presenceNotice({ health: { run_presence_scope: scope }, repo: REPO, indexed: true, env: {} });
  const out = compose({ notices: [notice], scopeKey: `${URL_}|acme|dev`, systemMessage: true, ...where });
  assert.equal(out.notice, notice.text);
}

test("presence is off until the notice for the server's audience was shown, and again when the audience widens", (t) => {
  const where = dirs(t);
  const ask = (opts = {}) => presenceFor({ scope: SCOPE, serverUrl: URL_, env: {}, ...where, ...opts });
  // No health answer kept: off.
  assert.equal(ask(), "off");
  writeRunFlags(URL_, { run_presence_scope: "maintainers" }, { tmp: where.tmp });
  assert.equal(ask(), "off", "the notice was not shown yet");
  shown("maintainers", where);
  assert.equal(ask(), "on");
  // A notice shown for another server, org or namespace does not count.
  assert.equal(ask({ scope: { ...SCOPE, namespace: "other" } }), "off");
  assert.equal(ask({ serverUrl: "http://other.test" }), "off");
  // The server widens the audience: off until that notice is shown.
  writeRunFlags(URL_, { run_presence_scope: "readers" }, { tmp: where.tmp });
  assert.equal(ask(), "off");
  shown("readers", where);
  assert.equal(ask(), "on");
  // Narrowed again: the wider notice covers it.
  writeRunFlags(URL_, { run_presence_scope: "maintainers" }, { tmp: where.tmp });
  assert.equal(ask(), "on");
  // The person's switch, off the record, no repository, and a server that shows none.
  assert.equal(ask({ env: { LOOM_RUN_PRESENCE: "off" } }), "off");
  assert.equal(ask({ env: { CLAUDE_PLUGIN_OPTION_RUN_PRESENCE: "false" } }), "off");
  assert.equal(ask({ view: { off: true } }), "off");
  assert.equal(ask({ scope: { ...SCOPE, repo: null } }), "off");
  writeRunFlags(URL_, { run_presence_scope: "off" }, { tmp: where.tmp });
  assert.equal(ask(), "off");
});

test("the variable outranks the plugin option, and both default to on", () => {
  assert.equal(runPresenceOption({}), true);
  assert.equal(runPresenceOption({ CLAUDE_PLUGIN_OPTION_RUN_PRESENCE: "false" }), false);
  assert.equal(runPresenceOption({ CLAUDE_PLUGIN_OPTION_RUN_PRESENCE: "false", LOOM_RUN_PRESENCE: "on" }), true);
  assert.equal(runPresenceOption({ LOOM_RUN_PRESENCE: "off" }), false);
});

test("the notice names its audience, what it sees and the switch the session has", () => {
  const notice = (scope, plugin) =>
    presenceNotice({ health: { run_presence_scope: scope }, repo: REPO, indexed: true, env: {}, plugin });
  const maintainers = notice("maintainers", true);
  assert.deepEqual(
    { ...maintainers, text: "" },
    { priority: 3, key: presenceNoticeKey(REPO), once: true, version: 1, text: "" },
  );
  assert.equal(
    maintainers.text,
    `Maintainers of acme/billing see your active Loom runs on it: ${PRESENCE_DISCLOSURE} ` +
      "Turn this off with the plugin option run_presence. This applies to runs you start from now on.",
  );
  const readers = notice("readers", false);
  assert.equal(readers.version, 2);
  assert.equal(
    readers.text,
    `Everyone who reads acme/billing's code index sees your active Loom runs on it: ${PRESENCE_DISCLOSURE} ` +
      "Turn this off with LOOM_RUN_PRESENCE=off. This applies to runs you start from now on.",
  );
  // No notice where nobody would see the runs, or the person turned it off.
  assert.equal(notice("off", true), null);
  assert.equal(presenceNotice({ health: {}, repo: REPO, indexed: true, env: {} }), null);
  assert.equal(presenceNotice({ health: null, repo: REPO, indexed: true, env: {} }), null);
  assert.equal(
    presenceNotice({ health: { run_presence_scope: "maintainers" }, repo: REPO, indexed: false, env: {} }),
    null,
  );
  assert.equal(
    presenceNotice({ health: { run_presence_scope: "maintainers" }, repo: null, indexed: true, env: {} }),
    null,
  );
  assert.equal(
    presenceNotice({
      health: { run_presence_scope: "maintainers" },
      repo: REPO,
      indexed: true,
      env: { LOOM_RUN_PRESENCE: "off" },
    }),
    null,
  );
});

test("the notice and the plugin option name every field the server shows of a run's presence", () => {
  const option = MANIFEST.userConfig.run_presence;
  assert.equal(option.type, "boolean");
  assert.equal(option.default, true);
  const texts = {
    maintainers: presenceNotice({
      health: { run_presence_scope: "maintainers" },
      repo: REPO,
      indexed: true,
      env: {},
    }).text,
    readers: presenceNotice({ health: { run_presence_scope: "readers" }, repo: REPO, indexed: true, env: {} }).text,
    option: option.description,
  };
  const words = new Set();
  for (const fields of Object.values(DISCLOSURE)) {
    for (const word of Object.values(fields)) if (word && word.length) words.add(JSON.stringify(word));
  }
  assert.ok(words.size >= 10, "the fixture names the fields' words");
  for (const [name, text] of Object.entries(texts)) {
    for (const entry of words) {
      const spellings = [JSON.parse(entry)].flat();
      assert.ok(
        spellings.some((w) => text.includes(w)),
        `${name} does not name ${spellings.join(" or ")}`,
      );
    }
    // What it never shows is said in the same text.
    assert.match(text, /goals, summaries, replies or commands/);
  }
});
