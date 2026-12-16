import { Suspense } from "react";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import { afterEach, expect, it } from "vitest";
import { optionalLazy } from "./optionalLazy";

// A render error would unmount the whole tree, the page beside the component with it.

afterEach(() => cleanup());

function show(load: () => Promise<{ Card: () => JSX.Element } | undefined>) {
  const Card = optionalLazy(load, (m) => m.Card);
  return render(
    <>
      <p>page</p>
      <Suspense fallback={<p>loading</p>}>
        <Card />
      </Suspense>
    </>,
  );
}

it("draws the component its module holds", async () => {
  show(() => Promise.resolve({ Card: () => <p>card</p> }));
  expect(await screen.findByText("card")).toBeInTheDocument();
});

it.each([
  ["the stale-chunk reload resolves the import to nothing", () => Promise.resolve(undefined)],
  ["the chunk cannot load", () => Promise.reject(new Error("chunk"))],
])("draws nothing when %s", async (_, load) => {
  const { container } = show(load);
  await waitFor(() => expect(screen.queryByText("loading")).toBeNull());
  expect(container).toHaveTextContent(/^page$/);
});
