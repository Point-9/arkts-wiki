// ArkTS/TypeScript 常驻解析服务（ADR-002）。
//
// 协议：stdin/stdout 上的 JSON-lines，一请求一响应，按到达顺序处理。
//   → {"op":"hello"}
//   ← {"op":"hello","ok":true,"protocol":"...","typescript_version":"...","parsers":{...}}
//   → {"op":"parse","job_id":N,"kind":"declaration"|"source","stage":"<绝对路径>","path":"<相对路径>","context":{...}}
//   ← {"op":"parse","job_id":N,"ok":true,"records":{...},"diagnostics":{...},"neutralization":{...}}
//   ← {"op":"parse","job_id":N,"ok":false,"error":"..."}
//   → {"op":"shutdown"}   ← {"op":"shutdown","ok":true}
//
// 约束：
//   * **stdout 只承载协议**。任何诊断信息一律写 stderr，否则会破坏帧边界。
//   * 使用 writeSync 写出：process.exit 会截断异步刷盘，曾导致输出静默丢失。
//   * 单个请求失败只影响该请求，服务继续运行（DAT-010）。

import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import process from "node:process";
import ts from "typescript";

import { parseDeclaration } from "./lib/declaration.mjs";
import { parseSource } from "./lib/source.mjs";
import { DECLARATION_NEUTRALIZATION_VERSION, SOURCE_NEUTRALIZATION_VERSION } from "./lib/neutralize.mjs";

const PROTOCOL_VERSION = "arkts-parser-1.0.0";

const PARSERS = {
  declaration: { fn: parseDeclaration, version: "1.0.0", neutralization: DECLARATION_NEUTRALIZATION_VERSION },
  source: { fn: parseSource, version: "1.0.0", neutralization: SOURCE_NEUTRALIZATION_VERSION },
};

// 防止任何库或误用的 console.log 污染协议流
console.log = (...args) => console.error(...args);

function writeLine(obj) {
  const buf = Buffer.from(`${JSON.stringify(obj)}\n`, "utf8");
  let written = 0;
  while (written < buf.length) {
    try {
      written += fs.writeSync(1, buf, written, buf.length - written);
    } catch (err) {
      if (err.code === "EAGAIN") continue;
      throw err;
    }
  }
}

// 路径必须落在暂存根内：请求方虽已校验，服务端仍需独立防护（路径穿越）
function resolveInside(stageRoot, relPath) {
  const root = path.resolve(stageRoot);
  const target = path.resolve(root, relPath.split("/").join(path.sep));
  const prefix = root.endsWith(path.sep) ? root : root + path.sep;
  if (target !== root && !target.startsWith(prefix)) {
    throw new Error(`路径越界: ${relPath}`);
  }
  return target;
}

function handleParse(request) {
  const parser = PARSERS[request.kind];
  if (!parser) throw new Error(`未知解析类型: ${request.kind}`);
  if (!request.stage || !request.path) throw new Error("parse 请求缺少 stage 或 path");

  const absPath = resolveInside(request.stage, request.path);
  const original = fs.readFileSync(absPath, "utf8");
  const ctx = request.context ?? {};
  const result = parser.fn(request.path, original, {
    snapshotId: ctx.snapshot_id ?? null,
    repoPath: ctx.repo_path ?? null,
    commit: ctx.commit ?? null,
    authorityLevel: ctx.authority_level ?? null,
    corpusDialect: ctx.corpus_dialect ?? null,
  });
  return {
    records: result.records,
    diagnostics: result.diagnostics,
    neutralization: result.neutralization,
    lines: result.lines,
    mode: result.mode ?? null,
  };
}

function main() {
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

  rl.on("line", (line) => {
    if (!line.trim()) return;
    let request;
    try {
      request = JSON.parse(line);
    } catch (err) {
      // 帧本身损坏，无法回关联 job_id，只能报告并继续
      writeLine({ op: "error", ok: false, error: `请求不是合法 JSON: ${err.message}` });
      return;
    }

    const jobId = request.job_id ?? null;
    try {
      switch (request.op) {
        case "hello":
          writeLine({
            op: "hello",
            job_id: jobId,
            ok: true,
            protocol: PROTOCOL_VERSION,
            typescript_version: ts.version,
            node_version: process.versions.node,
            parsers: Object.fromEntries(
              Object.entries(PARSERS).map(([k, v]) => [k, { version: v.version, neutralization: v.neutralization }]),
            ),
          });
          break;
        case "parse": {
          const payload = handleParse(request);
          writeLine({ op: "parse", job_id: jobId, ok: true, ...payload });
          break;
        }
        case "shutdown":
          writeLine({ op: "shutdown", job_id: jobId, ok: true });
          rl.close();
          break;
        default:
          writeLine({ op: request.op ?? "unknown", job_id: jobId, ok: false, error: `未知操作: ${request.op}` });
      }
    } catch (err) {
      writeLine({
        op: request.op ?? "unknown",
        job_id: jobId,
        ok: false,
        error: String(err && err.message ? err.message : err),
      });
    }
  });
}

main();
