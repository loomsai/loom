const fs = require("node:fs");

const PREVIEW_BYTES = 96 * 1024;

function renderSummary(report) {
  const clipped = report.length > PREVIEW_BYTES;
  const text = new TextDecoder("utf-8", { fatal: true }).decode(report.subarray(0, PREVIEW_BYTES), {
    stream: clipped,
  });
  const escaped = text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  const notice = clipped
    ? "Preview clipped at 96 KiB. Run the workflow's comparison command to inspect the full diff.\n\n"
    : "";
  return `## TypeScript API report\n\n${notice}<pre>${escaped}</pre>\n`;
}

if (require.main === module) {
  const descriptor = fs.openSync(process.argv[2], "r");
  try {
    const prefix = Buffer.alloc(PREVIEW_BYTES + 1);
    const length = fs.readSync(descriptor, prefix, 0, prefix.length, 0);
    fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY, renderSummary(prefix.subarray(0, length)));
  } finally {
    fs.closeSync(descriptor);
  }
}

module.exports = { PREVIEW_BYTES, renderSummary };
