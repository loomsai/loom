export class Foo {
  size: number;

  constructor(size: number) {
    this.size = size;
  }

  save(): number {
    return this.size;
  }
}

export function foo(): Foo {
  return new Foo(1);
}

export class FooBar extends Foo {}

export const TITLE = "Foo";
