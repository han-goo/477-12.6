import { spawnSync } from "node:child_process";
import { runPython } from "../scripts/python.mjs";

for (const args of [["--check", "web/app.js"], ["--test", "tests/web.test.mjs"]]) {
  const result = spawnSync(process.execPath, args, { stdio: "inherit" });
  if (result.status !== 0) process.exit(result.status ?? 1);
}

process.exit(runPython(["-B", "-m", "unittest", "discover", "-s", "tests", "-v"]));
