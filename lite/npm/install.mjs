import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { accessSync, constants, existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

// Digests of the standalone archives from the uv release. Verify before extracting.
const uvVersion = "0.12.19";
const archives = {
  "darwin-arm64": ["uv-aarch64-apple-darwin", "a9a8df1eedeb192f2e47e40e2faabfb387db4b850209118786d42f89dde3e0ba"],
  "linux-x64": ["uv-x86_64-unknown-linux-gnu", "23bf5552d220e0842b65c862097b2ebaeba0064b74eda5e565e77fd25969d8c8"],
  "linux-arm64": ["uv-aarch64-unknown-linux-gnu", "0804e9b164c64b6914182d5920c08551958a095986f10a3731056df701126436"],
  "win32-x64": ["uv-x86_64-pc-windows-msvc", "6dbb02d79e419522f1c500f0adb1cddcff0cda7d59b0d66ea7f5e3b4a1b2f5f0"],
};

function run(command, args, options) {
  const result = spawnSync(command, args, { stdio: "inherit", ...options });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(command + " failed (" + (result.signal ?? result.status) + ")");
}

async function downloadUv(temp, platform) {
  const [name, digest] = archives[platform];
  const windows = platform === "win32-x64";
  const archive = name + (windows ? ".zip" : ".tar.gz");
  const url = "https://github.com/astral-sh/uv/releases/download/" + uvVersion + "/" + archive;
  const response = await fetch(url, { signal: AbortSignal.timeout(120000) });
  if (!response.ok) throw new Error("Could not download " + url + " (HTTP " + response.status + ")");
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (createHash("sha256").update(bytes).digest("hex") !== digest) {
    throw new Error("SHA-256 mismatch for " + archive);
  }
  writeFileSync(join(temp, archive), bytes);
  const member = windows ? "uv.exe" : name + "/uv";
  // npm prepends project-local executables to PATH.
  const tar = windows ? join(process.env.SystemRoot, "System32", "tar.exe") : "/usr/bin/tar";
  run(tar, ["-xf", archive, member], { cwd: temp });
  return join(temp, member);
}

export async function ensureLite(home, version) {
  const platform = process.platform + "-" + process.arch;
  if (!Object.hasOwn(archives, platform)) throw new Error("Unsupported Loom Lite platform: " + platform);
  // A login service keeps using this absolute path after npx evicts its cache.
  const root = join(home, ".loom", "runtimes", platform);
  const release = join(root, version);
  const bin = join(release, "bin");
  const lite = join(bin, process.platform === "win32" ? "clickhouse-loom-lite.exe" : "clickhouse-loom-lite");
  try {
    accessSync(lite, constants.X_OK);
    return lite;
  } catch (err) {
    if (err.code !== "ENOENT") throw err;
  }

  console.error("Installing Loom Lite " + version + " in " + release);
  mkdirSync(release, { recursive: true, mode: 0o700 });
  const temp = mkdtempSync(join(release, "install-"));
  try {
    const uv = await downloadUv(temp, platform);
    const args = [
      "tool",
      "install",
      "--quiet",
      "--no-config",
      "--no-build",
      "--managed-python",
      "--python",
      "3.13",
      "clickhouse-loom-lite==" + version,
    ];
    const options = {
      cwd: temp,
      env: {
        ...process.env,
        UV_PYTHON_INSTALL_DIR: join(root, "python"),
        UV_TOOL_DIR: join(release, "tools"),
        UV_TOOL_BIN_DIR: bin,
      },
    };
    run(uv, args, options);
    // uv can accept an existing receipt even when the executable link is gone.
    if (!existsSync(lite)) run(uv, [...args, "--force"], options);
    accessSync(lite, constants.X_OK);
    return lite;
  } finally {
    rmSync(temp, { recursive: true, force: true });
  }
}
