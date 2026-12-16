import { Foo } from "./index.ts";
import * as m from "./models.ts";

export function make(size: number): Foo {
  return new m.Foo(size);
}

export function wrap() {
  return { Foo };
}
