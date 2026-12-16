import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InYourSessions } from "../components/InYourSessions";
import { act, cleanup, render, screen } from "../test/rtl";
import { docsText } from "./docsText";
import { useCollectionTakeUp } from "./useCollectionTakeUp";

const markNamespaceSeen = vi.fn();
const invalidateSharedCollections = vi.fn();
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  markNamespaceSeen: (...args: unknown[]) => markNamespaceSeen(...args),
}));
vi.mock("./collectionPlaces", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./collectionPlaces")>()),
  invalidateSharedCollections: (...args: unknown[]) => invalidateSharedCollections(...args),
}));

// The Library header as Documents wires it: the collection's row from the last list answer,
// read as taken up while the hook holds its name. `answer` lands a new list answer and
// `switchOrg` moves the page to another org, with the same rows.

type Row = { namespace: string; in_sessions: boolean | null };
let answer: (rows: Row[]) => void = () => {};
let switchOrg: (org: string) => void = () => {};

function Header({ first }: { first: Row[] }) {
  const [org, setOrg] = useState("acme");
  const [listed, setListed] = useState({ rows: first });
  answer = (rows) => setListed({ rows });
  switchOrg = setOrg;
  const { takenUp, takeUp } = useCollectionTakeUp(org, listed);
  const [row] = listed.rows;
  const entry = takenUp.has(row.namespace) ? { ...row, in_sessions: true } : row;
  return <InYourSessions entry={entry} kind="documents" onTakeUp={() => takeUp(row.namespace)} />;
}

const NOT_TAKEN = docsText("ui.sessions.not_taken");
const TAKEN = docsText("ui.sessions.documents_taken");
const TEAM: Row[] = [{ namespace: "col-team", in_sessions: false }];

/** A mark_seen the test settles by hand. */
function held() {
  let settle: { resolve: () => void; reject: (e: Error) => void } = { resolve: () => {}, reject: () => {} };
  markNamespaceSeen.mockReturnValue(
    new Promise<void>((resolve, reject) => {
      settle = { resolve, reject };
    }),
  );
  return settle;
}

async function takeUp() {
  await userEvent.click(screen.getByRole("button", { name: docsText("ui.sessions.take_up") }));
}

describe("useCollectionTakeUp", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  afterEach(() => cleanup());

  // Fails when the visit names another org or collection, the header waits for the visit
  // to read taken up, or the shared list is not read again once it is recorded.
  it("records a visit and reads taken up at once", async () => {
    const visit = held();
    render(<Header first={TEAM} />);
    await takeUp();
    expect(markNamespaceSeen).toHaveBeenCalledWith("acme", "col-team");
    expect(screen.getByText(TAKEN)).toBeInTheDocument();
    expect(invalidateSharedCollections).not.toHaveBeenCalled();
    await act(async () => visit.resolve());
    expect(invalidateSharedCollections).toHaveBeenCalledTimes(1);
    expect(screen.getByText(TAKEN)).toBeInTheDocument();
  });

  // Fails when a visit that was refused still reads taken up, or the refusal is not shown.
  it("a refused visit reads not taken up again and says why", async () => {
    const visit = held();
    render(<Header first={TEAM} />);
    await takeUp();
    await act(async () => visit.reject(new Error("offline")));
    expect(screen.getByText(NOT_TAKEN)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/^Couldn't take it up: /);
    expect(invalidateSharedCollections).not.toHaveBeenCalled();
  });

  // Fails when an answer read before the visit was recorded undoes it, or the answer read
  // after it does not decide: the list's own `false` then stands.
  it("the list answer read after the visit decides", async () => {
    const visit = held();
    render(<Header first={TEAM} />);
    await takeUp();
    act(() => answer(TEAM));
    expect(screen.getByText(TAKEN)).toBeInTheDocument();
    await act(async () => visit.resolve());
    expect(screen.getByText(TAKEN)).toBeInTheDocument();
    act(() => answer(TEAM));
    expect(screen.getByText(NOT_TAKEN)).toBeInTheDocument();
  });

  // Fails when a collection taken up in one org reads taken up in another that has one of
  // the same name.
  it("another org starts with none taken up", async () => {
    markNamespaceSeen.mockResolvedValue(undefined);
    render(<Header first={TEAM} />);
    await takeUp();
    expect(screen.getByText(TAKEN)).toBeInTheDocument();
    act(() => switchOrg("other"));
    expect(screen.getByText(NOT_TAKEN)).toBeInTheDocument();
  });
});
