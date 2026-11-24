// Offline unit tests for the dashboard's pure logic and route handlers.
// No test framework is installed: the tests are compiled with the project's
// TypeScript into a temporary directory and run with `node --test`. Route
// handlers run against a mocked fetch; nothing leaves the process.
import { spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const out = mkdtempSync(join(tmpdir(), "analysin-frontend-tests-"));
const tsc = createRequire(import.meta.url).resolve("typescript/bin/tsc");
let status = 1;
try {
  const build = spawnSync(process.execPath, [tsc, "-p", join(here, "tsconfig.json"), "--outDir", out], { stdio: "inherit" });
  if (build.status !== 0) throw new Error("TypeScript compilation failed");
  // "@/x" -> <out>/src/x, and a no-op "server-only" outside Next's react-server build.
  mkdirSync(join(out, "node_modules", "server-only"), { recursive: true });
  symlinkSync(join(out, "src"), join(out, "node_modules", "@"), "dir");
  writeFileSync(join(out, "node_modules", "server-only", "index.js"), "");
  const files = readdirSync(join(out, "tests")).filter((f) => f.endsWith(".test.js")).map((f) => join(out, "tests", f));
  status = spawnSync(process.execPath, ["--test", ...files], {
    stdio: "inherit",
    cwd: out,
    env: { ...process.env, ANALYSIN_FRONTEND_SRC: join(here, "..", "src") },
  }).status ?? 1;
} finally {
  rmSync(out, { recursive: true, force: true });
}
process.exit(status);
