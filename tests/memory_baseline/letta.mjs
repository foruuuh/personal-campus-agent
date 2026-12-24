// 仅测试 Letta Code 的文件分层语义，不启动 CLI 或连接服务。
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const { detectMemoryFormat, isCoreMemoryPath, isProjectedMemoryPath } =
  await import(pathToFileURL(resolve("memory-format.ts")));
assert.equal(detectMemoryFormat(".", false), "memfs-v1");
writeFileSync("MEMORY.md", "# Test", { flag: "wx" });
const format = detectMemoryFormat(".", false);
assert.equal(format, "memfs-v2");
assert.equal(isCoreMemoryPath("profile.md", format), true);
assert.equal(isCoreMemoryPath("research/notes.md", format), false);
const paths = new Set(["research/MEMORY.md"]);
assert.equal(isProjectedMemoryPath("research/notes.md", paths, format), true);
assert.equal(isProjectedMemoryPath("other/notes.md", paths, format), false);
assert.equal(isProjectedMemoryPath("skills/notes.md", paths, format), false);
