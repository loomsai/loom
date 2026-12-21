#!/usr/bin/env node
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { ensureLite } from "./install.mjs";

const { version } = JSON.parse(readFileSync(new URL("./package.json", import.meta.url)));
const args = process.argv.slice(2);

try {
  if (args.length === 1 && args[0] === "--version") {
    console.log(version);
  } else {
    if (process.platform !== "win32" && !process.execve) {
      throw new Error("Loom Lite needs Node.js 22.15 or later on the 22 line, or 23.11 or later");
    }
    const lite = await ensureLite(homedir(), version);
    if (process.platform === "win32") {
      const result = spawnSync(lite, args, { stdio: "inherit" });
      if (result.error) throw result.error;
      process.exitCode = result.status ?? 1;
    } else {
      // Signals go straight to the supervisor that drains the server and extractor.
      process.execve(lite, [lite, ...args], process.env);
    }
  }
} catch (err) {
  console.error("Loom Lite: " + err.message);
  process.exitCode = 1;
}
