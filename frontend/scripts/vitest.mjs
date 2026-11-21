// Runs Vitest. On Windows a terminal may report the drive letter in lower case
// (c:\...); Vitest then loads two copies of itself under differently spelled paths and
// finds no test suite, so it is started with an upper-case drive letter.
import { spawnSync } from "node:child_process";
import { join } from "node:path";

const cwd =
  process.platform === "win32" ? process.cwd().replace(/^[a-z]:/, (drive) => drive.toUpperCase()) : process.cwd();
const vitest = join(cwd, "node_modules", "vitest", "vitest.mjs");
const result = spawnSync(process.execPath, [vitest, "run", ...process.argv.slice(2)], { cwd, stdio: "inherit" });
process.exit(result.status ?? 1);
