import { describe, expect, it } from "vitest";
import {
  workerAccountStatusWords,
  workerCapabilityStatusWords,
  workerResourcesStatusWords,
  workerStatusWords,
} from "./workerStatusWords";

describe("workerStatusWords", () => {
  // Fails when a status loses its sentence, or when an unknown word is dropped or
  // worded as a known one.
  it("each status has its words and an unknown one is shown as sent", () => {
    expect(workerStatusWords("ok")).toBe("Synced");
    expect(workerStatusWords("")).toBe("Not synced yet");
    expect(workerStatusWords("denied")).toBe("Access was denied at the source");
    expect(workerStatusWords("reconnect")).toBe("Needs reconnecting: disconnect, then connect your account again.");
    expect(workerStatusWords("owner_unavailable")).toBe("The owner's account is unavailable");
    expect(workerStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerStatusWords("overloaded")).toBe("The source worker is busy: it is tried again");
    expect(workerStatusWords("timeout")).toBe("The source worker did not answer in time");
    expect(workerStatusWords("unsupported")).toBe("The source worker cannot read a selected resource");
    expect(workerStatusWords("stale")).toBe("The source changed, or the preview expired: preview again.");
    expect(workerStatusWords("name_taken")).toBe("That name is taken in this place.");
    expect(workerStatusWords("quarantined")).toBe("quarantined");
    // A word that names an object member is a word like any other.
    expect(workerStatusWords("toString")).toBe("toString");
  });

  // Fails when Loom's refusal of an accounts op is blamed on the source, when a call that
  // changed nothing is said to be tried again, or when the other words lose their sentences.
  it("an accounts op's refusal is worded as Loom's own, and any other word as a status", () => {
    expect(workerAccountStatusWords("denied")).toBe("You cannot manage worker accounts in this collection.");
    expect(workerAccountStatusWords("overloaded")).toBe("Loom was busy and changed nothing: try again.");
    expect(workerAccountStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerAccountStatusWords("quarantined")).toBe("quarantined");
    expect(workerAccountStatusWords("toString")).toBe("toString");
  });

  // Fails when a refused read of what a server supports is blamed on the source, when an
  // answer that could not be read names a selected resource, when a read only the person
  // repeats is said to be tried again, or when the other words lose their sentences.
  it("a capabilities answer's refusal is worded for the account, and any other word as a status", () => {
    expect(workerCapabilityStatusWords("denied")).toBe("Not available for this account");
    expect(workerCapabilityStatusWords("unsupported")).toBe("This server's answer could not be read.");
    expect(workerCapabilityStatusWords("reconnect")).toBe(
      "Needs reconnecting: disconnect, then connect your account again.",
    );
    expect(workerCapabilityStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerCapabilityStatusWords("overloaded")).toBe("The source worker is busy: try again.");
    expect(workerCapabilityStatusWords("timeout")).toBe("The source worker did not answer in time");
    expect(workerCapabilityStatusWords("quarantined")).toBe("quarantined");
    expect(workerCapabilityStatusWords("toString")).toBe("toString");
  });

  // Fails when a server that only lists, or is only searched, is said to offer neither, when
  // a refused listing is blamed on the source or said to be tried again, or when the other
  // words lose their sentences.
  it("an unsupported listing and an unsupported search each say which way is left", () => {
    expect(workerResourcesStatusWords("unsupported", false)).toBe(
      "This server does not list its resources. Search for them, or type the ids.",
    );
    expect(workerResourcesStatusWords("unsupported", true)).toBe(
      "This server cannot be searched. Clear the box to see its list, or type the ids.",
    );
    for (const searched of [false, true]) {
      expect(workerResourcesStatusWords("denied", searched)).toBe("Not available for this account");
      expect(workerResourcesStatusWords("reconnect", searched)).toBe(
        "Needs reconnecting: disconnect, then connect your account again.",
      );
      expect(workerResourcesStatusWords("unavailable", searched)).toBe("The source worker is unavailable");
      expect(workerResourcesStatusWords("overloaded", searched)).toBe("The source worker is busy: try again.");
      expect(workerResourcesStatusWords("timeout", searched)).toBe("The source worker did not answer in time");
      expect(workerResourcesStatusWords("quarantined", searched)).toBe("quarantined");
      expect(workerResourcesStatusWords("toString", searched)).toBe("toString");
    }
  });
});
