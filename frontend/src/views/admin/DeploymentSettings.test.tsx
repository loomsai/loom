import { act, cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ClickHouseFloor, SettingChange, SettingRow, SettingsList, SettingWarning } from "../../api";
import { useStore } from "../../lib/state";

const api = vi.hoisted(() => ({
  adminSettingsList: vi.fn(),
  adminSettingsHistory: vi.fn(),
  adminSettingSet: vi.fn(),
  adminSettingReset: vi.fn(),
}));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));
// The confirm dialog renders in the app shell, not here: every confirmation says yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));

import { DeploymentSettings, gapWords, matching, parsed, undoIsReset, warningSentence } from "./DeploymentSettings";

const row = (over: Partial<SettingRow>): SettingRow => ({
  name: "memory_ask_recency_weight",
  env: "LOOM_MEMORY_ASK_RECENCY_WEIGHT",
  value: 0.35,
  default: 0.2,
  source: "override",
  live: true,
  description: "memory.ask only: re-rank the synthesis window",
  ...over,
});

const ROWS: SettingRow[] = [
  row({}),
  row({
    name: "ch_host",
    env: "LOOM_CH_HOST",
    value: "clickhouse",
    default: "localhost",
    source: "env",
    live: false,
    description: "ClickHouse host",
  }),
  row({ name: "memory_search_default_mode", value: "rrf", default: "rrf", source: "default", description: "mode" }),
];
const ADMITTED: ClickHouseFloor = { version: "26.9.1.1", floor: "26.8.66.20", admitted: true };
const listAnswer = (settings: SettingRow[], clickhouse: ClickHouseFloor = ADMITTED): SettingsList => ({
  settings,
  clickhouse,
});
const CHANGE: SettingChange = {
  ts: "2026-01-02 03:04:05.000",
  actor: "cli:ops",
  name: "memory_ask_recency_weight",
  value: 0.35,
  previous: 0.2,
  previous_source: "default",
  cleared: false,
};

beforeEach(() => {
  api.adminSettingsList.mockResolvedValue(listAnswer(ROWS));
  api.adminSettingsHistory.mockResolvedValue([CHANGE]);
  api.adminSettingSet.mockResolvedValue({ setting: row({ value: 0.4 }), warnings: [] });
  api.adminSettingReset.mockResolvedValue({ setting: row({ value: 0.2, source: "default" }), warnings: [] });
  useStore.setState({ whoami: { authenticated: true, roles: ["platform_admin"] } as never });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("matching", () => {
  it("keeps changed, live and matching settings", () => {
    expect(matching(ROWS, "", true, false).map((r) => r.name)).toEqual(["memory_ask_recency_weight", "ch_host"]);
    expect(matching(ROWS, "", false, true).map((r) => r.name)).toEqual([
      "memory_ask_recency_weight",
      "memory_search_default_mode",
    ]);
    expect(matching(ROWS, "synthesis", false, false).map((r) => r.name)).toEqual(["memory_ask_recency_weight"]);
  });
  it("reads an edit as JSON when it parses, else as text, and a string setting as text", () => {
    expect(parsed("0.4", { default: 0.2 })).toBe(0.4);
    expect(parsed("true", { default: false })).toBe(true);
    expect(parsed("rrf", { default: 3 })).toBe("rrf");
    expect(parsed("123", { default: "" })).toBe("123"); // a namespace named 123
  });
  it("calls an undo a reset unless the value before was an override, or there was none", () => {
    expect(undoIsReset(CHANGE)).toBe(true);
    expect(undoIsReset({ ...CHANGE, previous_source: "override" })).toBe(false);
    expect(undoIsReset({ ...CHANGE, previous_source: null })).toBe(false);
  });
  it("counts an override at the default as changed, as the server does", () => {
    const at = row({ value: 0.2, default: 0.2, source: "override" });
    expect(matching([at], "", true, false)).toEqual([at]);
    expect(matching([row({ value: 0.2, default: 0.2, source: "env" })], "", true, false)).toEqual([]);
  });
});

describe("DeploymentSettings", () => {
  it("shows the ClickHouse version against the floor when the floor admits it", async () => {
    render(<DeploymentSettings />);
    expect(await screen.findByText("26.9.1.1 · floor 26.8.66.20")).toBeTruthy();
    expect(screen.getByText("Admitted")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("alerts when the ClickHouse version is below the floor", async () => {
    api.adminSettingsList.mockResolvedValue(
      listAnswer(ROWS, { version: "26.8.12.3", floor: "26.8.66.20", admitted: false }),
    );
    render(<DeploymentSettings />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "ClickHouse 26.8.12.3 is below Loom's floor 26.8.66.20: upgrade ClickHouse",
    );
    expect(screen.queryByText("Admitted")).toBeNull();
  });

  it("says the version is unread when the server could not read it", async () => {
    api.adminSettingsList.mockResolvedValue(listAnswer(ROWS, { version: null, floor: "26.8.66.20", admitted: null }));
    render(<DeploymentSettings />);
    expect(await screen.findByText("version unread · floor 26.8.66.20")).toBeTruthy();
    expect(screen.queryByText("Admitted")).toBeNull();
  });

  it("shows no ClickHouse line for a server that does not report it", async () => {
    api.adminSettingsList.mockResolvedValue({ settings: ROWS });
    render(<DeploymentSettings />);
    expect(await screen.findAllByText("memory_ask_recency_weight")).toHaveLength(2);
    expect(screen.queryByText("ClickHouse")).toBeNull();
  });

  it("lists the changed settings with their source and records", async () => {
    render(<DeploymentSettings />);
    expect(await screen.findAllByText("memory_ask_recency_weight")).toHaveLength(2); // the list and the record
    expect(screen.getByText("Environment")).toBeTruthy();
    expect(screen.queryByText("memory_search_default_mode")).toBeNull(); // at its default
    expect(screen.getByText("0.2 (undo: reset) → 0.35")).toBeTruthy();
    // A setting read at startup offers no change.
    expect(screen.queryByRole("button", { name: "Change ch_host" })).toBeNull();
  });

  it("offers the MCP reply ceiling as a live setting, with what it bounds", async () => {
    const ceiling = row({
      name: "mcp_reply_max_chars",
      env: "LOOM_MCP_REPLY_MAX_CHARS",
      value: 20000,
      default: 48000,
      description: "Most characters one MCP tool reply holds, from 8,000 to 1,000,000",
    });
    api.adminSettingsList.mockResolvedValue(listAnswer([ceiling]));
    render(<DeploymentSettings />);
    expect(await screen.findByText("mcp_reply_max_chars")).toBeTruthy();
    expect(screen.getByText(/one MCP tool reply holds/)).toBeTruthy();
    expect(screen.getByText("Live")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Change mcp_reply_max_chars" })).toBeTruthy();
  });

  it("changes a live setting, naming the value it replaces", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    fireEvent.change(screen.getByLabelText("New value for memory_ask_recency_weight"), { target: { value: "0.4" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    expect(api.adminSettingSet).toHaveBeenCalledWith("memory_ask_recency_weight", 0.4, 0.35);
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
  });

  it("sends the value the edit started from after a Refresh shows a newer one", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    fireEvent.change(screen.getByLabelText("New value for memory_ask_recency_weight"), { target: { value: "0.4" } });
    // Another admin sets 0.5 while the field is open; Refresh shows it.
    api.adminSettingsList.mockResolvedValue(listAnswer([row({ value: 0.5 }), ROWS[1]]));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    // Save names the value the edit saw, so the server refuses it rather than overwrite 0.5.
    expect(api.adminSettingSet).toHaveBeenCalledWith("memory_ask_recency_weight", 0.4, 0.35);
  });

  it("moves focus to the list when a reset takes the row off it", async () => {
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    api.adminSettingsList.mockResolvedValue(listAnswer([row({ value: 0.2, source: "default" }), ROWS[1]]));
    reset.focus();
    fireEvent.click(reset);
    await waitFor(() => expect(api.adminSettingReset).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByRole("button", { name: "Change memory_ask_recency_weight" })).toBeNull());
    await waitFor(() => expect(document.activeElement?.id).toBe("settings-list"));
  });

  /** Holds every list read from here on until the returned function gives its rows. */
  function heldList(): (rows: SettingRow[]) => Promise<void> {
    let land: (list: SettingsList) => void = () => {};
    api.adminSettingsList.mockReturnValue(
      new Promise<SettingsList>((resolve) => {
        land = resolve;
      }),
    );
    return (rows) =>
      act(async () => {
        land(listAnswer(rows));
      });
  }

  // Fails when focus is placed before the list is read again: the row's Change button
  // takes it, leaves with the row when the list lands, and nothing holds focus.
  it("places focus after a reset only once the list is read again", async () => {
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    const land = heldList();
    reset.focus();
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    // The reset is stored and the list is still being read: focus has not moved.
    expect(document.activeElement).toBe(reset);
    await land([row({ value: 0.2, source: "default" }), ROWS[1]]);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Change memory_ask_recency_weight" })).toBeNull());
    expect(document.activeElement?.id).toBe("settings-list");
  });

  // Fails when a reset answered while nothing holds focus hands it to the row's Change
  // button before the list is read again: under "Changed only" that button may leave with
  // its row.
  it("a reset hands focus that nothing holds to the list until the list is read again", async () => {
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    const land = heldList();
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "Change memory_ask_recency_weight" })).toBeTruthy();
    expect(document.activeElement?.id).toBe("settings-list");
    await land([row({ value: 0.2, source: "default" }), ROWS[1]]);
    expect(screen.queryByRole("button", { name: "Change memory_ask_recency_weight" })).toBeNull();
    expect(document.activeElement?.id).toBe("settings-list");
  });

  // Fails when a reset waits for a list other than the one shown when its write answers:
  // a read that lands between the press and the answer then counts as the read after the
  // reset, and the read that takes Reset away leaves focus on nothing.
  it("a reset waits for the list read after its answer, not for one that lands before it", async () => {
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    const landRefresh = heldList();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    let answer: (after: unknown) => void = () => {};
    api.adminSettingReset.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const land = heldList();
    reset.focus();
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingReset).toHaveBeenCalled());
    // The Refresh lands while the reset is on its way.
    await landRefresh([...ROWS]);
    await act(async () => {
      answer({ setting: row({ value: 0.2, source: "default" }), warnings: [] });
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(3));
    expect(document.activeElement).toBe(reset);
    await land([row({ value: 0.2, source: "default" }), ROWS[1]]);
    expect(screen.queryByRole("button", { name: "Reset memory_ask_recency_weight" })).toBeNull();
    expect(document.activeElement?.id).toBe("settings-list");
  });

  // Fails when a reset takes as the list to wait from one older than the render that
  // first looks: a read that lands in the same turn as the reset's answer then counts as
  // the read after the reset, and the read that takes Reset away leaves focus on nothing.
  it("a reset answered in the same turn as an earlier list read waits for its own read", async () => {
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    let landRefresh: (list: SettingsList) => void = () => {};
    api.adminSettingsList.mockReturnValue(
      new Promise<SettingsList>((resolve) => {
        landRefresh = resolve;
      }),
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    let answer: (after: unknown) => void = () => {};
    api.adminSettingReset.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const land = heldList();
    reset.focus();
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingReset).toHaveBeenCalled());
    await act(async () => {
      landRefresh(listAnswer([...ROWS]));
      answer({ setting: row({ value: 0.2, source: "default" }), warnings: [] });
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(3));
    expect(document.activeElement).toBe(reset);
    await land([row({ value: 0.2, source: "default" }), ROWS[1]]);
    expect(screen.queryByRole("button", { name: "Reset memory_ask_recency_weight" })).toBeNull();
    expect(document.activeElement?.id).toBe("settings-list");
  });

  // Fails when a save answered while the table holds focus (a press that does not focus
  // its button leaves it there) does not hand focus to the row's Change button at once.
  it("a save answered while the table holds focus hands it to Change at once", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    fireEvent.change(screen.getByLabelText("New value for memory_ask_recency_weight"), { target: { value: "0.4" } });
    let answer: (after: unknown) => void = () => {};
    api.adminSettingSet.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    heldList();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    screen.getByRole("table", { name: "Settings" }).focus();
    await act(async () => {
      answer({ setting: row({ value: 0.4 }), warnings: [] });
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change memory_ask_recency_weight" }));
  });

  // Fails when a save pressed while the field holds focus leaves focus on the page while
  // the list is read again: the field is gone, and the row's Change button, which stays,
  // has not taken it.
  it("hands focus to Change at once after a save, before the list is read again", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    const field = screen.getByLabelText("New value for memory_ask_recency_weight");
    fireEvent.change(field, { target: { value: "0.4" } });
    await waitFor(() => expect(document.activeElement).toBe(field));
    const land = heldList();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change memory_ask_recency_weight" }));
    await land([row({ value: 0.4 }), ROWS[1]]);
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change memory_ask_recency_weight" }));
  });

  // Fails when the list read after a save pulls focus back to the row from where the user
  // went meanwhile.
  it("leaves focus where the user moved it while the list is read again", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    fireEvent.change(screen.getByLabelText("New value for memory_ask_recency_weight"), { target: { value: "0.4" } });
    const land = heldList();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    const filter = screen.getByPlaceholderText(/Filter by name or description/);
    filter.focus();
    await land([row({ value: 0.4 }), ROWS[1]]);
    expect(screen.getByText("0.4")).toBeTruthy();
    expect(document.activeElement).toBe(filter);
  });

  // Fails when the list read after a save takes focus from the table, where a click on a
  // cell during the read put it.
  it("leaves focus on the table when the user clicked in it while the list is read again", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    fireEvent.change(screen.getByLabelText("New value for memory_ask_recency_weight"), { target: { value: "0.4" } });
    const land = heldList();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    const table = screen.getByRole("table", { name: "Settings" });
    table.focus();
    await land([row({ value: 0.4 }), ROWS[1]]);
    expect(screen.getByText("0.4")).toBeTruthy();
    expect(document.activeElement).toBe(table);
  });

  it("moves focus to the field it opens and back to Change when it closes", async () => {
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Change memory_ask_recency_weight" }));
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByLabelText("New value for memory_ask_recency_weight")),
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByRole("button", { name: "Change memory_ask_recency_weight" })),
    );
  });

  const BOUND = "knowledge_source_worker_copy_withhold_seconds";
  const bound = (over: Partial<SettingRow>) =>
    row({ name: BOUND, value: 129600, default: 129600, source: "default", description: "bound", ...over });
  const WARNING: SettingWarning = {
    code: "bound_shorter_than_turns",
    setting: BOUND,
    previous: 129600,
    previous_source: "default",
    sources: [
      { org: "acme", namespace: "fleet-scout", name: "notes", gap_seconds: 7200 },
      { org: "acme", namespace: "fleet-scout", name: "wiki", gap_seconds: 90000 },
    ],
    more: 3,
  };

  /** The page after a change of the bound to an hour that answered `warning`; the list
   *  read after it answers `listed`. */
  async function warnedChange(warning: SettingWarning, listed = 3600) {
    api.adminSettingsList.mockResolvedValue(listAnswer([bound({ value: 7200, source: "override" })]));
    api.adminSettingSet.mockResolvedValue({ setting: bound({ value: 3600, source: "override" }), warnings: [warning] });
    render(<DeploymentSettings />);
    fireEvent.click(await screen.findByRole("button", { name: `Change ${BOUND}` }));
    fireEvent.change(screen.getByLabelText(`New value for ${BOUND}`), { target: { value: "3600" } });
    api.adminSettingsList.mockResolvedValue(listAnswer([bound({ value: listed, source: "override" })]));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
  }

  // Fails when a warned change shows no notice under its row, leaves out a source, its
  // gap or the count of the others, or a change with no warning shows one.
  it("a warning lists its sources", async () => {
    await warnedChange(WARNING);
    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent(`${BOUND} is now shorter than the time between turns of 5 sources:`);
    expect(notice).toHaveTextContent("acme / fleet-scout / notes: turns 2 h apart");
    expect(notice).toHaveTextContent("acme / fleet-scout / wiki: turns 1 d 1 h apart");
    expect(notice).toHaveTextContent("and 3 more");
    expect(notice.closest("tr")).toHaveTextContent(BOUND);
    expect(warningSentence({ ...WARNING, sources: WARNING.sources!.slice(0, 1), more: 0 })).toBe(
      `${BOUND} is now shorter than the time between turns of 1 source:`,
    );
    expect(warningSentence({ code: "later_code", setting: BOUND })).toBe("");
    expect([45, 300, 7200, 90000, 2592000].map(gapWords)).toEqual(["45 s", "5 min", "2 h", "1 d 1 h", "30 d"]);
  });

  // Fails when Undo of a change whose value before was an override resets the setting, or
  // sends another value than the one before, or leaves the notice after it succeeded.
  it("undo writes the previous value", async () => {
    await warnedChange({ ...WARNING, previous: 7200, previous_source: "override" });
    api.adminSettingSet.mockResolvedValue({ setting: bound({ value: 7200, source: "override" }), warnings: [] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: `Undo the change of ${BOUND}` }));
    });
    expect(api.adminSettingSet).toHaveBeenLastCalledWith(BOUND, 7200, 3600);
    expect(api.adminSettingReset).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(3));
  });

  // Fails when Undo sends the row the list shows as the value in force: a list that has
  // not yet answered the change still shows the value before it, and the server refuses
  // a write that expects that value.
  it("undo expects the value its change stored", async () => {
    await warnedChange({ ...WARNING, previous: 7200, previous_source: "override" }, 7200);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: `Undo the change of ${BOUND}` }));
    });
    expect(api.adminSettingSet).toHaveBeenLastCalledWith(BOUND, 7200, 3600);
  });

  // Fails when Undo of a change whose value before was the default writes that value as
  // an override, or a refused Undo drops the notice.
  it("undo of a value that was not an override resets", async () => {
    await warnedChange(WARNING);
    api.adminSettingReset.mockRejectedValueOnce(new Error("the value moved"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: `Undo the change of ${BOUND}` }));
    });
    expect(api.adminSettingReset).toHaveBeenLastCalledWith(BOUND, 3600);
    expect(screen.getByRole("status")).toHaveTextContent("and 3 more");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: `Undo the change of ${BOUND}` }));
    });
    expect(api.adminSettingReset).toHaveBeenCalledTimes(2);
    expect(api.adminSettingSet).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  /** Presses a focused Undo whose answer drops the notice, with the list read after it held. */
  async function undoHeld() {
    const land = heldList();
    const undo = screen.getByRole("button", { name: `Undo the change of ${BOUND}` });
    undo.focus();
    await act(async () => {
      fireEvent.click(undo);
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole("status")).toBeNull();
    return land;
  }

  // Fails when an undo leaves focus on the page while the list is read again (Undo left
  // with its notice), or takes the row's Change button before that read says the row stays.
  it("an undo hands focus to the list at once, then to Change when the row stays", async () => {
    await warnedChange({ ...WARNING, previous: 7200, previous_source: "override" });
    api.adminSettingSet.mockResolvedValue({ setting: bound({ value: 7200, source: "override" }), warnings: [] });
    const land = await undoHeld();
    expect(document.activeElement?.id).toBe("settings-list");
    await land([bound({ value: 7200, source: "override" })]);
    expect(document.activeElement).toBe(screen.getByRole("button", { name: `Change ${BOUND}` }));
  });

  // Fails when an undo that takes its row off "Changed only" leaves focus on nothing.
  it("an undo keeps focus on the list when the row leaves it", async () => {
    await warnedChange(WARNING);
    const land = await undoHeld();
    expect(document.activeElement?.id).toBe("settings-list");
    await land([bound({})]);
    expect(screen.queryByRole("button", { name: `Change ${BOUND}` })).toBeNull();
    expect(document.activeElement?.id).toBe("settings-list");
  });

  // Fails when a change whose sources could not be checked says nothing, names a source,
  // or offers an Undo it has no value for.
  it("advice that is unavailable says the change is stored", async () => {
    await warnedChange({ code: "advice_unavailable", setting: BOUND });
    expect(screen.getByRole("status")).toHaveTextContent("The change is stored; the sources could not be checked.");
    expect(screen.queryByRole("button", { name: `Undo the change of ${BOUND}` })).toBeNull();
  });

  // Fails when a reset to the default that warns takes its row off "Changed only", and
  // with the row the notice and its Undo.
  it("a reset that warns keeps its row and its notice", async () => {
    api.adminSettingsList.mockResolvedValue(listAnswer([bound({ value: 2592000, source: "override" })]));
    api.adminSettingReset.mockResolvedValue({
      setting: bound({ value: 129600, source: "default" }),
      warnings: [{ ...WARNING, previous: 2592000, previous_source: "override" }],
    });
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: `Reset ${BOUND}` });
    api.adminSettingsList.mockResolvedValue(listAnswer([bound({})]));
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("button", { name: `Reset ${BOUND}` })).toBeNull());
    expect(screen.getByRole("status")).toHaveTextContent("and 3 more");
    expect(screen.getByRole("status").closest("tr")).toHaveTextContent(BOUND);
    // Undo sets the override back, expecting the default the reset left in force.
    api.adminSettingSet.mockResolvedValue({ setting: bound({ value: 2592000, source: "override" }), warnings: [] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: `Undo the change of ${BOUND}` }));
    });
    expect(api.adminSettingSet).toHaveBeenLastCalledWith(BOUND, 2592000, 129600);
  });

  // Fails when the page reads the value of a row the answer does not carry: a replica
  // that lacks the setting answers its reset with no row.
  it("a reset answered without a row leaves the page standing", async () => {
    api.adminSettingReset.mockResolvedValue({ setting: null, warnings: [] });
    render(<DeploymentSettings />);
    const reset = await screen.findByRole("button", { name: "Reset memory_ask_recency_weight" });
    await act(async () => {
      fireEvent.click(reset);
    });
    await waitFor(() => expect(api.adminSettingsList).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("table", { name: "Settings" })).toBeTruthy();
  });

  it("tells a caller without a platform admin claim, and reads nothing", () => {
    useStore.setState({ whoami: { authenticated: true, roles: ["org_admin"] } as never });
    render(<DeploymentSettings />);
    expect(screen.getByText("Platform admins only")).toBeTruthy();
    expect(api.adminSettingsList).not.toHaveBeenCalled();
  });
});
