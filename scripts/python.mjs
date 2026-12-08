import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";

export function runPython(args) {
  const candidates = process.platform === "win32"
    ? [{ command: "py", prefix: ["-3"] }, { command: "python", prefix: [] }, { command: "python3", prefix: [] }]
    : [{ command: "python3", prefix: [] }, { command: "python", prefix: [] }];

  for (const { command, prefix } of candidates) {
    const result = spawnSync(command, [...prefix, ...args], { stdio: "inherit" });
    if (result.error?.code === "ENOENT") continue;
    if (result.error) throw result.error;
    return result.status ?? 1;
  }
  console.error("未找到 Python 3。请先安装 Python 3.10 或更新版本。");
  return 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exit(runPython(process.argv.slice(2)));
}
