/**
 * Add document's transcription options: shown for an audio or video file only, sent as
 * `transcription` with the options changed from their defaults, refused before sending past
 * the server's bounds, and followed through the transcribe stage in the words of
 * `ingestStep`. A server a release behind that did not read them has its job cancelled.
 * Every role that may add a document sees them.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  knowledgeFormats: vi.fn(),
  uploadKnowledgeFile: vi.fn(),
  ingestKnowledge: vi.fn(),
  knowledgeIngestStatus: vi.fn(),
  cancelIngestion: vi.fn(),
  liveRevision: vi.fn(),
  listKnowledge: vi.fn(),
  listCollections: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));
import { toast } from "../components/Toast";
import {
  cancelIngestion,
  ingestKnowledge,
  type KnowledgeIngestJob,
  type KnowledgeIngestStatus,
  knowledgeFormats,
  knowledgeIngestStatus,
  listCollections,
  listKnowledge,
  liveRevision,
  uploadKnowledgeFile,
} from "../api";
import { ingestClock, ingestStep } from "../lib/fileIngest";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ROLE_NAMESPACE, renderAsRoles } from "../test/renderAsRoles";
import { Documents } from "../views/Documents";
import { AddDocumentDialog } from "./AddDocumentDialog";

const realSleep = ingestClock.sleep;
const identity = { org: "o", namespace: "n" };
const CANCELLED = "Not applied by this server: transcription options. The upload was cancelled; nothing was stored.";
/** The ingest answer of a server a release behind, which queued the file without the options. */
const QUEUED_WITHOUT: KnowledgeIngestJob = {
  ingestion_id: "job-1",
  state: "pending",
  source_uri: "standup.m4a",
  ignored_args: ["transcription"],
};

function media(state: string, more: Partial<KnowledgeIngestStatus> = {}): KnowledgeIngestStatus {
  return {
    found: true,
    ingestion_id: "job-1",
    source_uri: "standup.m4a",
    state,
    stage: "",
    error_code: "",
    error_message: "",
    format: "audio",
    coverage: null,
    warnings: [],
    chunks: 5,
    revision: 1,
    ...more,
  };
}

function mount() {
  const onAdded = vi.fn();
  render(<AddDocumentDialog open onOpenChange={vi.fn()} identity={identity} onAdded={onAdded} />);
  return { dialog: screen.getByRole("dialog"), onAdded };
}

async function pick(dialog: HTMLElement, name: string, type: string) {
  await waitFor(() => expect(knowledgeFormats).toHaveBeenCalled());
  const user = userEvent.setup({ applyAccept: false });
  await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["bytes"], name, { type }));
  return user;
}

/** Language `de`, Label speakers and two words. */
async function setOptions(dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) {
  await user.type(within(dialog).getByLabelText("Spoken language"), "de");
  await user.click(within(dialog).getByRole("radio", { name: "Label speakers" }));
  await user.type(within(dialog).getByLabelText("Words to recognise"), "Acme Cloud{Enter}quorum");
}

const upload = (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) =>
  user.click(within(dialog).getByRole("button", { name: "Upload" }));

beforeEach(() => {
  ingestClock.sleep = async () => {};
  vi.mocked(knowledgeFormats).mockResolvedValue({
    formats: [
      { format: "pdf", extensions: ["pdf"], media_types: ["application/pdf"], available: true },
      { format: "text", extensions: ["txt"], media_types: ["text/plain"], available: true },
      { format: "audio", extensions: ["m4a"], media_types: ["audio/mp4"], available: true },
      { format: "video", extensions: ["mp4"], media_types: ["video/mp4"], available: true },
    ],
    max_upload_bytes: 1_000_000,
    refused_extensions: [],
    default_format: "text",
  });
  vi.mocked(uploadKnowledgeFile).mockResolvedValue({
    upload_id: "up-1",
    sha256: "",
    size: 5,
    filename: "standup.m4a",
    format: "audio",
    expires_at: "",
  });
  vi.mocked(ingestKnowledge).mockResolvedValue({
    ingestion_id: "job-1",
    state: "pending",
    source_uri: "standup.m4a",
  });
  vi.mocked(liveRevision).mockResolvedValue(null);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  ingestClock.sleep = realSleep;
});

describe("AddDocumentDialog transcription options", () => {
  it("shows the options for an audio or video file and not for a PDF", async () => {
    const { dialog } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    const options = within(dialog).getByRole("group", { name: "Transcription" });
    expect(within(options).getByRole("radio", { name: "Transcriber default" })).toBeChecked();
    expect(await axeViolations(dialog)).toEqual([]);
    await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["%PDF"], "spec.pdf"));
    expect(within(dialog).queryByRole("group", { name: "Transcription" })).toBeNull();
    await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["v"], "demo.mp4"));
    expect(within(dialog).getByRole("group", { name: "Transcription" })).toBeInTheDocument();
  });

  // Fails when a plain upload sends the field: a server a release behind would name it as
  // ignored, and the upload would be cancelled for nothing.
  it("sends no transcription with every option at its default", async () => {
    vi.mocked(knowledgeIngestStatus).mockResolvedValue(media("ready"));
    const { dialog, onAdded } = mount();
    await upload(dialog, await pick(dialog, "standup.m4a", "audio/mp4"));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(vi.mocked(ingestKnowledge).mock.calls[0][1].transcription).toBeUndefined();
  });

  it("sends the changed options and follows the transcribe stage to the end", async () => {
    // Each pause waits until the test releases it.
    let release = () => {};
    ingestClock.sleep = () => new Promise<void>((r) => (release = r));
    vi.mocked(knowledgeIngestStatus)
      .mockResolvedValueOnce(media("pending", { stage: "transcribe" }))
      .mockResolvedValueOnce(media("processing", { stage: "transcribe" }))
      .mockResolvedValueOnce(media("ready"));
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    expect(await within(dialog).findByRole("status")).toHaveTextContent("Queued for transcription…");
    expect(vi.mocked(ingestKnowledge).mock.calls[0][1]).toMatchObject({
      upload_id: "up-1",
      transcription: { language: "de", diarize: true, vocabulary: ["Acme Cloud", "quorum"] },
    });
    release();
    await waitFor(() => expect(within(dialog).getByRole("status")).toHaveTextContent("Transcribing…"));
    release();
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls.at(-1)).toEqual(["Added standup.m4a: revision 1, transcribed.", "ok"]);
  });

  it("refuses a word past the bound and a language that is no tag before anything is sent", async () => {
    const { dialog } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    const language = within(dialog).getByLabelText("Spoken language");
    const words = within(dialog).getByLabelText("Words to recognise");
    await user.type(language, "English");
    await user.type(words, "x".repeat(65));
    await upload(dialog, user);
    expect(language).toHaveAccessibleDescription(/English is not a language tag/);
    expect(words).toHaveAccessibleDescription(/A word is at most 64 characters; "x+" has 65\./);
    expect(uploadKnowledgeFile).not.toHaveBeenCalled();
    // Fixed, the refusals go and the press sends.
    vi.mocked(knowledgeIngestStatus).mockResolvedValue(media("ready"));
    await user.clear(language);
    await user.type(language, "en");
    await user.clear(words);
    expect(language).not.toHaveAccessibleDescription(/not a language tag/);
    await upload(dialog, user);
    await waitFor(() => expect(uploadKnowledgeFile).toHaveBeenCalled());
  });

  // Fails when a press on a file that takes no options marks them checked: a tag half typed
  // for the next file would be refused before any press checked it.
  it("says nothing under the options until a press has checked them", async () => {
    vi.mocked(uploadKnowledgeFile).mockRejectedValue(new Error("the connection closed"));
    const { dialog } = mount();
    const user = await pick(dialog, "spec.pdf", "application/pdf");
    await upload(dialog, user);
    await within(dialog).findByRole("alert");
    await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["a"], "standup.m4a"));
    const language = within(dialog).getByLabelText("Spoken language");
    await user.type(language, "e");
    expect(language).not.toHaveAccessibleDescription(/not a language tag/);
  });

  // Fails when the dialog words a transcription's end in its own words: the code and the
  // reason are knowledge.ingest_status's, as `ingestStep` says them.
  for (const [code, message] of [
    ["too_long", "the recording is 5 hours long; this deployment transcribes up to 4 hours"],
    ["no_speech", "the recording holds no speech"],
  ] as const) {
    it(`says a transcription that failed ${code} as ingestStep does`, async () => {
      const failed = media("failed", { stage: "transcribe", error_code: code, error_message: message });
      vi.mocked(knowledgeIngestStatus).mockResolvedValue(failed);
      const { dialog, onAdded } = mount();
      const user = await pick(dialog, "standup.m4a", "audio/mp4");
      await setOptions(dialog, user);
      await upload(dialog, user);
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(`standup.m4a: ${ingestStep(failed)}`);
      expect(onAdded).not.toHaveBeenCalled();
    });
  }

  it("shows an over_quota wait as ingestStep does and goes on following", async () => {
    ingestClock.sleep = () => new Promise<void>(() => {});
    const waiting = media("pending", {
      stage: "transcribe",
      error_code: "over_quota",
      error_message: "the namespace used its daily audio quota",
      next_attempt_at: "2026-03-01T14:30:00Z",
    });
    vi.mocked(knowledgeIngestStatus).mockResolvedValue(waiting);
    const { dialog } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    expect(await within(dialog).findByRole("status")).toHaveTextContent(ingestStep(waiting));
    expect(within(dialog).getByRole("button", { name: "Stop ingestion" })).toBeInTheDocument();
  });

  // Fails when a job a server a release behind queued without the options is followed: the
  // recording would be transcribed without them and shown as added.
  it("cancels a job whose options the server did not read, and keeps the form", async () => {
    vi.mocked(ingestKnowledge).mockResolvedValue(QUEUED_WITHOUT);
    vi.mocked(cancelIngestion).mockResolvedValue({ found: true, state: "cancelled", cancelled: true });
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    expect(await within(dialog).findByText(CANCELLED)).toBeInTheDocument();
    expect(cancelIngestion).toHaveBeenCalledWith(identity, "job-1");
    expect(knowledgeIngestStatus).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(onAdded).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).getByLabelText("Spoken language")).toHaveValue("de");
    expect(within(dialog).getByRole("button", { name: "Upload" })).toBeEnabled();
  });

  it("says a cancel that failed may leave the upload added without the options", async () => {
    vi.mocked(ingestKnowledge).mockResolvedValue(QUEUED_WITHOUT);
    vi.mocked(cancelIngestion).mockRejectedValue(new Error("the connection closed"));
    const { dialog } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Not applied by this server: transcription options. Cancelling the upload failed, so it may be added without them: the connection closed",
    );
  });

  // Fails when a job that published before its cancel is said to be not stored: the document
  // stands, without the options, and the Library lists it.
  it("says a job that published before its cancel was added without the options", async () => {
    vi.mocked(ingestKnowledge).mockResolvedValue(QUEUED_WITHOUT);
    vi.mocked(cancelIngestion).mockResolvedValue({ found: true, state: "ready", cancelled: false });
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    expect(
      await within(dialog).findByText(
        "Not applied by this server: transcription options. standup.m4a was already added without them.",
      ),
    ).toBeInTheDocument();
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a page left during the ingest call leaves the job queued: the recording would
  // be transcribed without its options, and nobody told.
  it("cancels a job queued without the options after the page has gone", async () => {
    let answer: (job: KnowledgeIngestJob) => void = () => {};
    vi.mocked(ingestKnowledge).mockReturnValue(new Promise((r) => (answer = r)));
    vi.mocked(cancelIngestion).mockResolvedValue({ found: true, state: "cancelled", cancelled: true });
    const { dialog } = mount();
    const user = await pick(dialog, "standup.m4a", "audio/mp4");
    await setOptions(dialog, user);
    await upload(dialog, user);
    await waitFor(() => expect(ingestKnowledge).toHaveBeenCalled());
    cleanup();
    answer(QUEUED_WITHOUT);
    await waitFor(() => expect(cancelIngestion).toHaveBeenCalledWith(identity, "job-1"));
    expect(knowledgeIngestStatus).not.toHaveBeenCalled();
  });
});

describe("Add document's transcription options by role", () => {
  beforeEach(() => {
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [], next_cursor: null });
    vi.mocked(listCollections).mockResolvedValue({ collections: [], next_cursor: null });
    useStore.setState({
      authed: true,
      identity: { org: "dev", namespace: ROLE_NAMESPACE, agent: "loom-ui" },
      view: "knowledge",
    });
    history.replaceState(null, "", "/documents");
  });
  afterEach(() => {
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  // Fails when a role that may add a document is not offered the options, or a viewer
  // reaches them: the op's own role decides who adds, and the options follow it.
  it("shows them to every role that may add a document, and a viewer opens no Add document", async () => {
    await renderAsRoles(
      () => <Documents />,
      ["viewer", "writer", "admin"],
      async (role, view) => {
        const user = userEvent.setup({ applyAccept: false });
        // The empty Library's one Add, once the list is read.
        await view.findByText("No documents yet");
        const add = view.getByRole("button", { name: "Add document" });
        await user.click(add);
        if (role === "viewer") {
          expect(add).toHaveAttribute("aria-disabled", "true");
          expect(view.queryByRole("dialog")).toBeNull();
          return;
        }
        const dialog = await view.findByRole("dialog", { name: "Add document" });
        await pick(dialog, "standup.m4a", "audio/mp4");
        expect(within(dialog).getByRole("group", { name: "Transcription" }), role).toBeInTheDocument();
      },
    );
  });
});
