/**
 * Private channels on a slack add: the section is shown only where the list allows them and
 * `namespace.get` answers the place restricted; a standard place gets the command that
 * restricts it and the guide, and a read that is out or failed shows nothing. Members access
 * is the default; namespace access sends nothing until the audience statement is ticked.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../api";
import { addKnowledgeSource } from "../api/knowledgeSources";
import { sourceAddBody, SLACK_PRIVATE_ABOUT, SLACK_PRIVATE_WORDS, type SourceForm } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "research" };
const TOKEN = "xoxb-1234567890-abcdefghij";
const SECRET_CHANNEL = "G0123SECR";
const COMMAND = "loom namespace set research classification=restricted --apply";

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function classified(classification: "standard" | "restricted") {
  vi.mocked(getNamespace).mockResolvedValue({ namespace: NS.namespace, classification } as Awaited<
    ReturnType<typeof getNamespace>
  >);
}

function open(slackPrivateChannels: boolean) {
  render(
    <AddSourceDialog
      open
      onOpenChange={() => {}}
      {...NS}
      label="Research"
      noun="namespace"
      onAdded={vi.fn()}
      slackPrivateChannels={slackPrivateChannels}
    />,
  );
  fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "research-chat" } });
  fireEvent.change(screen.getByRole("textbox", { name: "Channels" }), { target: { value: SECRET_CHANNEL } });
  fireEvent.change(screen.getByLabelText(/^Bot token/), { target: { value: TOKEN } });
}

/** The `kind_options` the `n`th add call sends. */
function sentOptions(n: number): unknown {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  const body = sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
  return "kind_options" in body ? body.kind_options : undefined;
}

describe("private channels on a slack add", () => {
  it("shows nothing where the deployment does not allow them", () => {
    classified("restricted");
    open(false);
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.legend)).toBeNull();
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.restrict)).toBeNull();
    expect(getNamespace).not.toHaveBeenCalled();
  });

  it("names the command that restricts a standard place, with the guide, and offers no option", async () => {
    classified("standard");
    open(true);
    expect(await screen.findByText(SLACK_PRIVATE_WORDS.restrict)).toBeInTheDocument();
    expect(screen.getByText(COMMAND)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy command" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: new RegExp(SLACK_PRIVATE_WORDS.guide) })).toHaveAttribute(
      "href",
      expect.stringContaining("guides/tokens-and-grants#restrict-a-namespace"),
    );
    expect(screen.queryByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read })).toBeNull();
    expect(getNamespace).toHaveBeenCalledWith(NS, expect.anything());
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("shows nothing while the namespace read is out or after it failed", async () => {
    vi.mocked(getNamespace).mockReturnValue(new Promise(() => {}));
    open(true);
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.legend)).toBeNull();
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.restrict)).toBeNull();
    cleanup();
    vi.mocked(getNamespace).mockRejectedValue(new Error("unread"));
    open(true);
    await waitFor(() => expect(getNamespace).toHaveBeenCalledTimes(2));
    await Promise.resolve();
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.legend)).toBeNull();
    expect(screen.queryByText(SLACK_PRIVATE_WORDS.restrict)).toBeNull();
  });

  it("offers members access by default on a restricted place and sends it with the check", async () => {
    classified("restricted");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
    open(true);
    const read = await screen.findByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read });
    fireEvent.click(read);
    expect(screen.getByRole("radio", { name: SLACK_PRIVATE_WORDS.members })).toBeChecked();
    expect(screen.getByText(SLACK_PRIVATE_ABOUT)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    expect(sentOptions(0)).toEqual({ private_channels: { access: "members" } });
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("sends namespace access with the audience statement only once a person ticks it", async () => {
    classified("restricted");
    vi.mocked(addKnowledgeSource).mockRejectedValue(new Error("stop"));
    open(true);
    fireEvent.click(await screen.findByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read }));
    fireEvent.click(screen.getByRole("radio", { name: SLACK_PRIVATE_WORDS.namespace("Research") }));
    const attest = screen.getByRole("checkbox", { name: SLACK_PRIVATE_WORDS.attest("Research") });
    expect(attest).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    expect(sentOptions(0)).toEqual({ private_channels: { access: "namespace" } });
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    fireEvent.click(attest);
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentOptions(1)).toEqual({ private_channels: { access: "namespace" }, audience_attested: true });
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
