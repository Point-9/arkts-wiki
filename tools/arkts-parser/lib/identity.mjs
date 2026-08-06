// 稳定标识与版本证据解析。行为必须与 Python 侧 identity.py 保持一致。

import crypto from "node:crypto";

export function stableId(...parts) {
  // 必须对 JSON 转义形式做哈希：直接 update(字符串) 会把未配对代理项统一替换为 U+FFFD，
  // 导致不同名字（如内建声明中的孤立代理项）哈希相同而相互覆盖（DAT-023）。
  return crypto.createHash("sha256").update(JSON.stringify(parts)).digest("hex").slice(0, 24);
}

// 同一 qualified_name + kind 可能重复出现（重载签名、不同组件各自的 build 方法）。
// 必须为重复项追加出现序号，否则入库时相互覆盖，丢失真实 API 事实（DAT-024）。
export function makeOccurrenceCounter() {
  const seen = new Map();
  return (key) => {
    const n = seen.get(key) ?? 0;
    seen.set(key, n + 1);
    return n === 0 ? "" : `#${n}`;
  };
}

// OpenHarmony SDK 的 @since / @deprecated 不是纯数字，而是“版本 + 运行时形态”复合值，
// 例如 `23 static`、`26.0.0 staticonly`、`12 dynamic`（DAT-016a）。
const VERSION_VALUE_RE = /^([0-9][0-9.]*)\s*(dynamiconly|staticonly|dynamic|static)?$/i;

export function parseVersionValue(value) {
  if (!value) return null;
  const cleaned = String(value).trim().replace(/^since\s+/i, "");
  const match = VERSION_VALUE_RE.exec(cleaned);
  if (!match) {
    return { raw: value, version_text: null, version_scheme: "unparsed", api_level: null, runtime_flavor: null };
  }
  const text = match[1];
  const flavor = match[2] ? match[2].toLowerCase() : null;
  const isApiLevel = /^\d+$/.test(text);
  return {
    raw: value,
    version_text: text,
    version_scheme: isApiLevel ? "api_level" : "semver",
    api_level: isApiLevel ? Number(text) : null,
    runtime_flavor: flavor,
  };
}

// ArkTS 语言版本由运行时形态决定，而不是文件扩展名（DAT-016b）。
export function languageVersionFromFlavor(flavor) {
  if (flavor === "dynamic" || flavor === "dynamiconly") return "1.1";
  if (flavor === "static" || flavor === "staticonly") return "1.2";
  return null;
}
