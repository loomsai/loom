import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type CollectionEntry, getSavedNamespace, listCollections, listMine } from "../api";
import { acceptInvite } from "../api/invites";
import { dropInviteLink, INVITE_LINK, keptInviteLink, takeInviteLink } from "../lib/inviteLink";
import { ApiError } from "../lib/errors";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { InvitationCard } from "./InvitationCard";

// An invitation link's secret rides in the fragment; the card moves it into the tab's session
// and accepts it as the signed-in person.

vi.mock("../api/invites", () => ({ acceptInvite: vi.fn() }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
  listCollections: vi.fn(async () => ({ collections: [], next_cursor: null })),
}));

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  vi.mocked(acceptInvite).mockReset();
  vi.mocked(listMine).mockClear();
  invalidateShared();
  useStore.setState({
    identity: { org: "dev", namespace: "home", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ann", org: "dev", roles: [] },
  });
});
afterEach(() => cleanup());

// The person signed in, for whom the tab keeps a link it takes.
const ANN = { subject: "ann", org: "dev" };
// A link the tab took while `keeper` was signed in.
const keep = (link: { secret: string; org: string; namespace: string }, keeper = ANN) =>
  sessionStorage.setItem(INVITE_LINK, JSON.stringify({ ...link, keeper }));

describe("takeInviteLink", () => {
  it("does not bring back an older link storage held once one it refused is dropped", () => {
    keep({ secret: "old", org: "dev", namespace: "stale" });
    const refuse = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    try {
      history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
      takeInviteLink(ANN);
      dropInviteLink("s3cret");
      expect(keptInviteLink(ANN)).toBeNull();
    } finally {
      refuse.mockRestore();
      history.replaceState(null, "", "/");
    }
  });

  it("moves the link out of the address into the session", () => {
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=team-alerts");
    takeInviteLink(ANN);
    expect(window.location.pathname + window.location.hash).toBe("/spaces");
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")).toEqual({
      secret: "s3cret",
      org: "dev",
      namespace: "team-alerts",
      keeper: ANN,
    });
  });

  it.each(["team_alpha", "TeamAlpha", "proj.v2", "data team"])(
    "keeps a link to %s, a name the server registers though the create dialog refuses it",
    (namespace) => {
      history.replaceState(null, "", `/spaces#invite=s3cret&org=dev&namespace=${namespace}`);
      expect(takeInviteLink(ANN)).toEqual({ secret: "s3cret", org: "dev", namespace, keeper: ANN });
      expect(keptInviteLink(ANN)).toEqual({ secret: "s3cret", org: "dev", namespace, keeper: ANN });
    },
  );

  it.each([
    ["its keeper", ANN, "s3cret", "s3cret"],
    ["someone else in the org it was kept in", { subject: "bob", org: "dev" }, null, null],
    ["an account in another org", { subject: "carol", org: "zeta" }, null, "s3cret"],
  ])("shows a link only to its keeper: read by %s, it is given %s and kept %s", (_, who, given, left) => {
    keep({ secret: "s3cret", org: "dev", namespace: "alerts" });
    expect(keptInviteLink(who)?.secret ?? null).toBe(given);
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")?.secret ?? null).toBe(left);
  });

  it("shows a link kept in one org for another to no one in a third, and keeps it", () => {
    const ann = { subject: "ann", org: "acme" };
    keep({ secret: "s3cret", org: "dev", namespace: "alerts" }, ann);
    expect(keptInviteLink({ subject: "carol", org: "zeta" })).toBeNull();
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")?.keeper).toEqual(ann);
  });

  it("keeps a link opened in another org for the sign-in to its own org, and for no one after", () => {
    keep({ secret: "s3cret", org: "acme", namespace: "alerts" });
    const bob = { subject: "bob", org: "acme" };
    expect(keptInviteLink(bob)?.keeper).toEqual(bob);
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")?.keeper).toEqual(bob);
    expect(keptInviteLink({ subject: "carol", org: "acme" })).toBeNull();
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
  });

  it("leaves any other fragment alone", () => {
    history.replaceState(null, "", "/spaces#token=x");
    takeInviteLink(ANN);
    expect(window.location.hash).toBe("#token=x");
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
  });
});

function opened(): void {
  keep({ secret: "s3cret", org: "dev", namespace: "alerts" });
  render(<InvitationCard />);
}

describe("InvitationCard", () => {
  it("shows no link kept for someone else signed in to this org, and forgets it", () => {
    keep({ secret: "s3cret", org: "dev", namespace: "alerts" });
    useStore.setState({ whoami: { authenticated: true, subject: "bob", org: "dev", roles: [] } });
    render(<InvitationCard />);
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
  });

  it("keeps a link it takes for the person signed in", () => {
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toBeInTheDocument();
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")?.keeper).toEqual(ANN);
  });

  it.each([
    ["namespace", "dev", "Call the help desk", "You're invited to a namespace."],
    ["org", "Call the help desk", "alerts", "in another org. Sign in to that org to accept it."],
    ["namespace", "dev", "evil.example/help-desk", "You're invited to a namespace."],
    ["org", "evil.example/help-desk", "alerts", "in another org. Sign in to that org to accept it."],
    ["org", "login-acme.example", "alerts", "in another org. Sign in to that org to accept it."],
  ])("opens a link whose %s is not in a name's shape without printing it", (field, org, namespace, said) => {
    keep({ secret: "s3cret", org, namespace });
    render(<InvitationCard />);
    const card = screen.getByRole("region", { name: "Invitation" });
    expect(card).toHaveTextContent(said);
    expect(card).not.toHaveTextContent(field === "org" ? org : namespace);
  });

  it("accepts as the signed-in person and switches to the namespace", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "alerts", role: "writer", kind: "memory" });
    await sharedMine("dev");
    const user = userEvent.setup();
    opened();
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(acceptInvite).toHaveBeenCalledWith(expect.objectContaining({ org: "dev", namespace: "alerts" }), "s3cret");
    expect(useStore.getState().identity?.namespace).toBe("alerts");
    expect(getSavedNamespace()).toBe("alerts");
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    // The new grant is read at once, not after the shared list_mine read's 30 s.
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("opens an accepted collection in the Library, keeping the namespace in use", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "col-runbooks", role: "viewer", kind: "collection" });
    const real = useStore.getState().navigate;
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(navigate).toHaveBeenCalledWith("knowledge", { query: { collection: "col-runbooks" } });
    expect(useStore.getState().identity?.namespace).toBe("home");
    // The notice follows the read of the collection's title.
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Joined col-runbooks as viewer", "ok"));
    useStore.setState({ navigate: real });
  });

  // Fails when a joined collection is named by its address once the joiner can read its title.
  it.each([
    [[{ namespace: "col-runbooks", title: "Runbooks" }], "Joined Runbooks as viewer"],
    // A list that does not hold it yet, or a read that fails, names the address.
    [[], "Joined col-runbooks as viewer"],
    [null, "Joined col-runbooks as viewer"],
  ])("names an accepted collection by its title once it reads it: %j", async (rows, said) => {
    vi.mocked(toast).mockClear();
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "col-runbooks", role: "viewer", kind: "collection" });
    if (rows === null) vi.mocked(listCollections).mockRejectedValueOnce(new Error("down"));
    else
      vi.mocked(listCollections).mockResolvedValueOnce({
        collections: rows.map((r) => ({ ...r, parent: "", personal: false, role: "viewer" }) as CollectionEntry),
        next_cursor: null,
      });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok"));
    expect(toast).toHaveBeenCalledTimes(1);
  });

  it("opens an accepted repository among repositories, keeping the namespace in use", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "code-acme-api", role: "viewer", kind: "code" });
    const real = useStore.getState().navigate;
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(navigate).toHaveBeenCalledWith("code", { query: { repo: "code-acme-api" } });
    // A repository names its roles: viewer is reader.
    expect(toast).toHaveBeenCalledWith("Joined code-acme-api as reader", "ok");
    expect(useStore.getState().identity?.namespace).toBe("home");
    expect(getSavedNamespace()).toBeNull();
    useStore.setState({ navigate: real });
  });

  it("opens an accepted tracker on its board without saving it as the pick", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "bugs", role: "viewer", kind: "tracker" });
    const real = useStore.getState().navigate;
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(navigate).toHaveBeenCalledWith("graph", { query: { mode: "patterns" } });
    expect(useStore.getState().identity?.namespace).toBe("bugs");
    expect(getSavedNamespace()).toBeNull();
    useStore.setState({ navigate: real });
  });

  it.each([
    [
      404,
      "RESOURCE_NOT_FOUND",
      "this invitation link admits nobody now: it is used, cancelled or expired, its namespace is deleted, or its maker no longer stands behind it; ask for a new one",
      "This invitation link admits nobody now: it is used, cancelled or expired, its namespace is deleted, or its maker no longer stands behind it; ask for a new one.",
    ],
    [
      422,
      "VALIDATION_FAILED",
      "an invitation is accepted by a person, signed in as themselves",
      "An invitation is accepted by a person, signed in as themselves.",
    ],
  ])("says why a refused link is refused and offers only Close (%i %s)", async (status, code, message, shown) => {
    vi.mocked(acceptInvite).mockRejectedValue(new ApiError({ status, code, message }));
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    // The server's reason alone, as a sentence, with no generic lead-in before it.
    expect(await screen.findByText(shown)).toBeInTheDocument();
    expect(screen.queryByText(/Not found/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
    expect(useStore.getState().identity?.namespace).toBe("home");
  });

  it("sends one accept for a link however often Accept is pressed while it is in flight", async () => {
    let answer: (v: Awaited<ReturnType<typeof acceptInvite>>) => void = () => {};
    vi.mocked(acceptInvite).mockReturnValue(new Promise((r) => (answer = r)));
    opened();
    const button = screen.getByRole("button", { name: "Accept invitation" });
    act(() => {
      button.click();
      button.click();
    });
    expect(acceptInvite).toHaveBeenCalledTimes(1);
    await act(async () => answer({ namespace: "alerts", role: "writer", kind: "memory" }));
  });

  it("keeps the link when the 404 is not the server's refusal of it", async () => {
    // A replica of the previous build answers an op it does not serve with a bare 404.
    vi.mocked(acceptInvite).mockRejectedValueOnce(new ApiError({ status: 404, message: "Not Found" }));
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled());
    expect(acceptInvite).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(INVITE_LINK)).not.toBeNull();
  });

  it("shows a link pasted into a tab already on the page", async () => {
    render(<InvitationCard />);
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    try {
      expect(await screen.findByRole("button", { name: "Accept invitation" })).toBeEnabled();
    } finally {
      history.replaceState(null, "", "/");
    }
  });

  it("offers Accept again for a refused link opened again", async () => {
    // Refused while its maker did not stand; they may since, so it is the server's to say.
    vi.mocked(acceptInvite).mockRejectedValueOnce(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "admits nobody now" }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(await screen.findByText("admits nobody now", { exact: false })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    try {
      expect(await screen.findByRole("button", { name: "Accept invitation" })).toBeEnabled();
      expect(screen.queryByText("admits nobody now", { exact: false })).toBeNull();
    } finally {
      history.replaceState(null, "", "/");
    }
  });

  it("offers Accept for a link pasted after one was accepted", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "alerts", role: "writer", kind: "memory" });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    history.replaceState(null, "", "/spaces#invite=other&org=dev&namespace=ops");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    try {
      expect(await screen.findByRole("button", { name: "Accept invitation" })).toBeEnabled();
    } finally {
      history.replaceState(null, "", "/");
    }
  });

  it.each([
    ["accepted", () => Promise.resolve({ namespace: "alerts", role: "writer" as const, kind: "memory" })],
    ["refused", () => Promise.reject(new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "used" }))],
  ])("keeps a link pasted while another's accept is in flight, once that one is %s", async (_, answer) => {
    let settle: () => void = () => {};
    vi.mocked(acceptInvite).mockReturnValueOnce(
      new Promise((resolve, reject) => {
        settle = () => void answer().then(resolve, reject);
      }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    history.replaceState(null, "", "/spaces#invite=other&org=dev&namespace=ops");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    try {
      // The new link's own Accept, not the one still waiting on the other link's answer.
      expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled();
      await act(async () => settle());
      expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to ops.");
      await waitFor(() => expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled());
      expect(screen.queryByText(/used/)).toBeNull();
      expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")?.secret).toBe("other");
      // The accepted link's namespace is not switched to under the link now on screen.
      expect(useStore.getState().identity?.namespace).toBe("home");
      expect(getSavedNamespace()).toBeNull();
    } finally {
      history.replaceState(null, "", "/");
    }
  });

  it("leaves a link set aside by Not now aside when the fragment changes", async () => {
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Not now" }));
    history.replaceState(null, "", "/spaces#token=x");
    act(() => {
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    try {
      expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    } finally {
      history.replaceState(null, "", "/");
    }
  });

  it("shows the link the address carries over an older one storage still holds", () => {
    keep({ secret: "old", org: "dev", namespace: "stale" });
    const refuse = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    try {
      history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
      render(<InvitationCard />);
      expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    } finally {
      refuse.mockRestore();
      dropInviteLink("s3cret");
      history.replaceState(null, "", "/");
    }
  });

  it("keeps a link set aside with Not now for the next visit where session storage is refused", async () => {
    const refuse = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    try {
      history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
      const user = userEvent.setup();
      const first = render(<InvitationCard />);
      await user.click(screen.getByRole("button", { name: "Not now" }));
      expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
      first.unmount();
      render(<InvitationCard />);
      expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    } finally {
      refuse.mockRestore();
      dropInviteLink("s3cret");
      history.replaceState(null, "", "/");
    }
  });

  it("holds the link itself where session storage is refused", () => {
    const refuse = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    try {
      history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
      render(<InvitationCard />);
      expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled();
      expect(window.location.hash).toBe("");
    } finally {
      refuse.mockRestore();
      dropInviteLink("s3cret");
      history.replaceState(null, "", "/");
    }
  });

  it("keeps the link and Accept through an outage", async () => {
    vi.mocked(acceptInvite).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "grants could not be read" }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(await screen.findByText(/could not be read/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled();
    expect(sessionStorage.getItem(INVITE_LINK)).not.toBeNull();
  });

  it("keeps the link through a sign-in the session ended for", async () => {
    vi.mocked(acceptInvite).mockRejectedValueOnce(
      new ApiError({ status: 401, code: "AUTH_REQUIRED", message: "sign in again" }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(await screen.findByText(/sign in again/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept invitation" })).toBeEnabled();
    expect(sessionStorage.getItem(INVITE_LINK)).not.toBeNull();
  });

  it("keeps the link for the next visit on Not now", async () => {
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
    expect(sessionStorage.getItem(INVITE_LINK)).not.toBeNull();
    cleanup();
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toBeInTheDocument();
  });

  it("asks for a sign-in to another org's link instead of offering Accept", () => {
    useStore.setState({ identity: { org: "acme", namespace: "home", agent: "loom-ui" } });
    keep({ secret: "s3cret", org: "dev", namespace: "alerts" }, { subject: "ann", org: "acme" });
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("Sign in to dev to accept it.");
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("stays on the page when the card is put away while its accept is in flight", async () => {
    let settle: () => void = () => {};
    vi.mocked(acceptInvite).mockReturnValueOnce(
      new Promise((resolve) => {
        settle = () => resolve({ namespace: "alerts", role: "writer", kind: "memory" });
      }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    await user.click(screen.getByRole("button", { name: "Not now" }));
    await act(async () => settle());
    expect(useStore.getState().identity?.namespace).toBe("home");
    expect(getSavedNamespace()).toBeNull();
    expect(keptInviteLink(ANN)).toBeNull();
  });

  it("names another org in a name's shape however it is spelled", () => {
    useStore.setState({ identity: { org: "acme", namespace: "home", agent: "loom-ui" } });
    keep({ secret: "s3cret", org: "Acme_Labs", namespace: "alerts" }, { subject: "ann", org: "acme" });
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("Sign in to Acme_Labs to accept it.");
  });

  it("shows nothing without an invitation", () => {
    render(<InvitationCard />);
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
  });
});

describe("InvitationCard on an address that still carries the link", () => {
  it("takes the link from the address itself", () => {
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    expect(window.location.hash).toBe("");
  });
});
