// 声明文件（.d.ts / .d.ets / .static.d.ets）精确解析。
//
// 覆盖需求：DAT-005（符号、签名、注释抽取）、DAT-016（版本证据）、
// DAT-017（声明文件为签名事实源）、DAT-018（extraction_mode=declaration）。
//
// `.d.ets` 与 `*.static.d.ets` 不是 TypeScript 已知扩展名，因此按内容以 `.d.ts` 语法
// 逐文件调用官方 parser，不做跨文件类型检查：语法解析对签名、修饰符与 JSDoc 标签
// 的抽取是完备的，且避免声明间模块解析失败导致整体中断。

import ts from "typescript";

import { languageVersionFromFlavor, makeOccurrenceCounter, parseVersionValue, stableId } from "./identity.mjs";
import { DECLARATION_RULES, annotationNamesOf, neutralize } from "./neutralize.mjs";

const SCHEMA_VERSION = 1;

// 需要单独提取为结构化字段的 JSDoc 标签（DAT-016 版本证据）
const VERSION_TAGS = new Set([
  "since", "deprecated", "useinstead", "syscap", "crossplatform", "form", "atomicservice",
  "stagemodelonly", "famodelonly", "systemapi", "arkts", "permission", "throws", "returns",
  "param", "type", "default", "readonly", "static", "test",
]);

const CONTAINER_KINDS = {
  [ts.SyntaxKind.InterfaceDeclaration]: "interface",
  [ts.SyntaxKind.ClassDeclaration]: "class",
  [ts.SyntaxKind.EnumDeclaration]: "enum",
  [ts.SyntaxKind.ModuleDeclaration]: "namespace",
};

const MEMBER_KINDS = {
  [ts.SyntaxKind.PropertySignature]: "property",
  [ts.SyntaxKind.PropertyDeclaration]: "property",
  [ts.SyntaxKind.MethodSignature]: "method",
  [ts.SyntaxKind.MethodDeclaration]: "method",
  [ts.SyntaxKind.EnumMember]: "enum_member",
  [ts.SyntaxKind.ConstructSignature]: "construct_signature",
  [ts.SyntaxKind.CallSignature]: "call_signature",
  [ts.SyntaxKind.IndexSignature]: "index_signature",
  [ts.SyntaxKind.Constructor]: "constructor",
  [ts.SyntaxKind.GetAccessor]: "getter",
  [ts.SyntaxKind.SetAccessor]: "setter",
};

function arktsLanguageVersion(relPath) {
  return relPath.endsWith(".static.d.ets") ? "1.2" : "1.1";
}

// TS 只认识 .ts/.d.ts，把 ArkTS 声明扩展名映射为等价的 TS 文件名用于解析
function parseFileName(relPath) {
  if (relPath.endsWith(".static.d.ets")) return relPath.replace(/\.static\.d\.ets$/, ".static.d.ts");
  if (relPath.endsWith(".d.ets")) return relPath.replace(/\.d\.ets$/, ".d.ts");
  return relPath;
}

function tagComment(tag) {
  const comment = tag.comment;
  if (comment === undefined) return "";
  if (typeof comment === "string") return comment.trim();
  return comment.map((part) => (typeof part === "string" ? part : part.text ?? "")).join("").trim();
}

function collectJsDoc(node) {
  const tags = {};
  const raw = [];
  let description = "";
  try {
    for (const tag of ts.getJSDocTags(node)) {
      const name = tag.tagName.getText();
      const value = tagComment(tag);
      raw.push({ tag: name, value });
      if (!Object.hasOwn(tags, name)) tags[name] = [];
      tags[name].push(value);
    }
    const docs = node.jsDoc;
    if (Array.isArray(docs) && docs.length > 0) {
      const last = docs[docs.length - 1];
      if (typeof last.comment === "string") description = last.comment.trim();
      else if (Array.isArray(last.comment)) {
        description = last.comment.map((p) => p.text ?? "").join("").trim();
      }
    }
  } catch {
    // JSDoc 抽取失败不影响符号本体
  }
  return { tags, raw, description };
}

function modifiersOf(node) {
  const out = [];
  const mods = ts.canHaveModifiers(node) ? ts.getModifiers(node) : undefined;
  for (const mod of mods ?? []) out.push(ts.tokenToString(mod.kind) ?? String(mod.kind));
  if (node.questionToken) out.push("optional");
  return out;
}

function headerText(node, sourceFile) {
  const full = node.getText(sourceFile);
  const brace = full.indexOf("{");
  const header = brace > 0 ? full.slice(0, brace).trim() : full.trim();
  return header.replace(/\s+/g, " ").slice(0, 2000);
}

function signatureText(node, sourceFile) {
  return node.getText(sourceFile).replace(/\s+/g, " ").trim().slice(0, 2000);
}

function nameOf(node) {
  if (node.name) {
    if (ts.isIdentifier(node.name) || ts.isStringLiteral(node.name)) return node.name.text;
    return node.name.getText();
  }
  return null;
}

export function parseDeclaration(relPath, original, context) {
  const annotationNames = annotationNamesOf(original);
  const { text, applied } = neutralize(original, DECLARATION_RULES);
  const sourceFile = ts.createSourceFile(
    parseFileName(relPath),
    text,
    ts.ScriptTarget.Latest,
    /* setParentNodes */ true,
    ts.ScriptKind.TS,
  );

  const diagnostics = (sourceFile.parseDiagnostics ?? []).map((d) => ({
    code: d.code,
    message: ts.flattenDiagnosticMessageText(d.messageText, " "),
    line: d.start === undefined ? null : sourceFile.getLineAndCharacterOfPosition(d.start).line + 1,
  }));

  const languageVersion = arktsLanguageVersion(relPath);
  const clean = diagnostics.length === 0;
  const symbols = [];
  const nextSuffix = makeOccurrenceCounter();

  function emit(node, kind, name, parentQualified, signature) {
    if (!name) return null;
    if (kind === "interface" && annotationNames.has(name)) kind = "annotation";
    const qualified = parentQualified ? `${parentQualified}.${name}` : name;
    const { tags, raw, description } = collectJsDoc(node);
    const start = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line + 1;
    const end = sourceFile.getLineAndCharacterOfPosition(node.getEnd()).line + 1;
    const versionEvidence = {};
    for (const tag of Object.keys(tags)) {
      if (VERSION_TAGS.has(tag)) versionEvidence[tag] = tags[tag];
    }
    const sinceParsed = parseVersionValue(tags.since?.[0]);
    const deprecatedParsed = parseVersionValue(tags.deprecated?.[0]);
    const flavorVersion = languageVersionFromFlavor(sinceParsed?.runtime_flavor);
    const suffix = nextSuffix(`${qualified}\u0000${kind}`);
    symbols.push({
      schema_version: SCHEMA_VERSION,
      symbol_id: stableId(context.repoPath, relPath, qualified, kind, suffix),
      snapshot_id: context.snapshotId,
      repo_path: context.repoPath,
      commit: context.commit,
      file_path: relPath,
      kind,
      name,
      qualified_name: qualified,
      parent_qualified_name: parentQualified,
      signature,
      modifiers: modifiersOf(node),
      line_start: start,
      line_end: end,
      description,
      jsdoc_tags: tags,
      jsdoc_raw: raw,
      version_evidence: versionEvidence,
      since: tags.since?.[0] ?? null,
      since_parsed: sinceParsed,
      api_level: sinceParsed?.api_level ?? null,
      runtime_flavor: sinceParsed?.runtime_flavor ?? null,
      deprecated_since: tags.deprecated?.[0] ?? null,
      deprecated_parsed: deprecatedParsed,
      use_instead: tags.useinstead?.[0] ?? null,
      syscap: tags.syscap?.[0] ?? null,
      is_system_api: Object.hasOwn(tags, "systemapi"),
      is_crossplatform: Object.hasOwn(tags, "crossplatform"),
      is_atomicservice: Object.hasOwn(tags, "atomicservice"),
      is_form: Object.hasOwn(tags, "form"),
      arkts_tag: tags.arkts?.[0] ?? null,
      arkts_language_version: flavorVersion ?? languageVersion,
      arkts_language_version_evidence: flavorVersion ? "since_runtime_flavor" : "declaration_filename",
      authority_level: context.authorityLevel,
      corpus_dialect: context.corpusDialect,
      version_status: Object.hasOwn(tags, "since")
        ? sinceParsed && sinceParsed.version_scheme !== "unparsed"
          ? "explicit"
          : "explicit_unparsed"
        : "unknown",
      extraction_mode: "declaration",
      file_has_parse_diagnostics: !clean,
      syntax_neutralization: Object.keys(applied).length > 0 ? applied : null,
      symbol_confidence: clean ? 1.0 : 0.8,
    });
    return qualified;
  }

  function visit(node, parentQualified) {
    const containerKind = CONTAINER_KINDS[node.kind];
    if (containerKind) {
      const name = nameOf(node);
      const qualified = emit(node, containerKind, name, parentQualified, headerText(node, sourceFile));
      const nextParent = qualified ?? parentQualified;
      if (ts.isModuleDeclaration(node)) {
        if (node.body) ts.forEachChild(node.body, (child) => visit(child, nextParent));
        return;
      }
      for (const member of node.members ?? []) {
        const memberKind = MEMBER_KINDS[member.kind];
        if (memberKind) {
          emit(member, memberKind, nameOf(member), nextParent, signatureText(member, sourceFile));
        }
      }
      return;
    }

    if (ts.isFunctionDeclaration(node)) {
      emit(node, "function", nameOf(node), parentQualified, signatureText(node, sourceFile));
      return;
    }
    if (ts.isTypeAliasDeclaration(node)) {
      emit(node, "type_alias", nameOf(node), parentQualified, signatureText(node, sourceFile));
      return;
    }
    if (ts.isVariableStatement(node)) {
      for (const decl of node.declarationList.declarations) {
        const name = nameOf(decl);
        const { tags } = collectJsDoc(node);
        const target = Object.keys(tags).length > 0 ? node : decl;
        emit(target, "variable", name, parentQualified, signatureText(decl, sourceFile));
      }
      return;
    }
    ts.forEachChild(node, (child) => visit(child, parentQualified));
  }

  ts.forEachChild(sourceFile, (child) => visit(child, null));

  return {
    records: { symbols },
    diagnostics: { count: diagnostics.length, first: diagnostics.slice(0, 3) },
    neutralization: applied,
    lines: sourceFile.getLineStarts().length,
  };
}
