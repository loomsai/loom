// The plugin's port of the section split (lib/doc-sections.mjs) gives every
// document of the shared corpus the sections, offsets and hashes its
// expected.json pins, which tests/unit/test_doc_sections_conformance.py holds
// the server to: the checkout comparison hashes a local section as the server
// hashed trunk's.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { bodySha256, hashedSections, sectionFinder, textSha256 } from "../lib/doc-sections.mjs";

const CORPUS = new URL("../../../tests/fixtures/doc_sections/", import.meta.url);
const EXPECTED = JSON.parse(fs.readFileSync(new URL("expected.json", CORPUS), "utf8"));
const read = (name) => fs.readFileSync(new URL(name, CORPUS), "utf8");

test("the corpus holds the documents expected.json pins", () => {
  const documents = fs.readdirSync(CORPUS).filter((name) => name.endsWith(".md"));
  assert.deepEqual(documents.sort(), Object.keys(EXPECTED).sort());
});

for (const [name, sections] of Object.entries(EXPECTED)) {
  test(`hashedSections: ${name}`, () => {
    assert.deepEqual(hashedSections(read(name)), sections);
  });
}

test("sectionFinder finds each pinned section by its path and ordinal", () => {
  for (const [name, sections] of Object.entries(EXPECTED)) {
    const find = sectionFinder(read(name));
    for (const s of sections) {
      const found = find(s.path, s.ordinal);
      assert.equal(found && textSha256(found), s.subtree_sha256 || s.body_sha256, `${name} ${s.path}`);
    }
  }
});

test("an empty-bodied heading's text is its subtree, a body's its own", () => {
  const text = "# Guide\n\n## Install\n\nRun the installer.\n\n# Next\n\nMore.\n";
  const find = sectionFinder(text);
  const guide = find(["Guide"]);
  assert.equal(guide.body_sha256, bodySha256(""));
  assert.equal(guide.text, "\n## Install\n\nRun the installer.\n\n");
  assert.equal(textSha256(guide), bodySha256(guide.text));
  assert.equal(find(["Guide", "Install"]).text, "\nRun the installer.\n\n");
});

test("a second sibling of one path is ordinal 2, and an absent section is null", () => {
  const text = "# A\n\none\n\n# A\n\ntwo\n";
  const find = sectionFinder(text);
  assert.equal(find(["A"], 2).text, "\ntwo\n");
  assert.equal(find(["A"], 3), null);
  assert.equal(find(["B"]), null);
  assert.equal(sectionFinder("no heading at all\n")(["A"]), null);
});

test("the body hash drops marker lines and whitespace runs, and reads NFC", () => {
  assert.equal(bodySha256("a  b\n<!-- loom:covers x.py -->\n\tc"), bodySha256("a b c"));
  assert.equal(bodySha256("café"), bodySha256("café"));
  assert.notEqual(bodySha256("a b"), bodySha256("a c"));
});
