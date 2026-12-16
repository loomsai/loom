import assert from "node:assert/strict";
import { test } from "node:test";

import { Foo, FooBar, TITLE, foo } from "./index.ts";
import { make, wrap } from "./use.ts";

test("make builds the class through the namespace import", () => {
  const x = make(3);
  assert.ok(x instanceof Foo);
  assert.equal(x.save(), 3);
  assert.equal(foo().save(), 1);
});

test("the shorthand keeps its key", () => {
  assert.equal(wrap().Foo, Foo);
});

test("names that are text stay", () => {
  // A rename leaves text and other names alone; a textual replace lengthens them.
  assert.equal(TITLE.length, 3);
  assert.equal(FooBar.name.length, 6);
});
