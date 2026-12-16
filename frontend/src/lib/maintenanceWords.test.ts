import { describe, expect, it } from "vitest";
import { batchStatus, previewNote, runStatusLabel } from "./maintenanceWords";

describe("maintenanceWords", () => {
  // Fails when a run's badge shows the stored word, when a status of a later build is
  // dropped or worded as a known one, or when a word that names an object member finds a
  // label there.
  it("a run's status reads in sentence case, and one this build does not know as sent", () => {
    expect(runStatusLabel("written")).toBe("Written");
    expect(runStatusLabel("failed")).toBe("Failed");
    expect(runStatusLabel("skipped")).toBe("Skipped");
    expect(runStatusLabel("refused_lossy")).toBe("refused_lossy");
    expect(runStatusLabel("constructor")).toBe("constructor");
  });

  // Fails when the count of failed attempts is shown beside a status it does not describe:
  // a batch being worked on, a held one, or one that finished after earlier failures.
  it("the attempt is named on a failed and on a waiting batch only", () => {
    expect(batchStatus("failed", 8)).toBe("failed · attempt 8");
    expect(batchStatus("pending", 2)).toBe("pending · attempt 2");
    expect(batchStatus("pending", 0)).toBe("pending");
    expect(batchStatus("running", 2)).toBe("running");
    expect(batchStatus("held", 2)).toBe("held");
    expect(batchStatus("done", 2)).toBe("done");
  });

  // Fails when the note says "no user" of a preview that reads a user's memories, or
  // names a user of one that reads the agent's own.
  it("the preview note names no user, or the user", () => {
    expect(previewNote(200, 1, "")).toBe(
      "Previewing reads the newest 200 memories of the agent that belong to no user. Memories written in the last hour are left out. Each cluster found costs one model call. Nothing is written.",
    );
    expect(previewNote(200, 1, "u-42")).toBe(
      "Previewing reads the newest 200 memories of the agent that belong to u-42. Memories written in the last hour are left out. Each cluster found costs one model call. Nothing is written.",
    );
    expect(previewNote(50, 2, "")).toContain("Memories written in the last 2 hours are left out.");
  });
});
