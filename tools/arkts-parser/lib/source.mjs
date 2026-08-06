// ArkTS 工程代码（`.ets` / `.ts`）容错解析。
//
// 覆盖需求：DAT-005（符号抽取）、DAT-007（示例工程关系的代码侧证据）、
// DAT-018（`.ets` 走容错解析，失败降级为模式抽取并记录 extraction_mode 与 symbol_confidence）。
//
// 与 declaration.mjs 的区别：工程代码中的 `struct` 前面通常没有 export/declare，需要更宽的
// 中和规则；解析结果一律**不视为官方签名**，仅用于建立示例工程与组件/API 的关系。

import ts from "typescript";

import { makeOccurrenceCounter, stableId } from "./identity.mjs";
import { SOURCE_RULES, neutralize } from "./neutralize.mjs";

const SCHEMA_VERSION = 1;

const COMPONENT_DECORATORS = new Set([
  "Entry", "Component", "ComponentV2", "Reusable", "ReusableV2", "CustomDialog", "Preview",
]);
const STATE_DECORATORS = new Set([
  "State", "Prop", "Link", "Provide", "Consume", "ObjectLink", "Watch", "StorageLink",
  "StorageProp", "LocalStorageLink", "LocalStorageProp", "Local", "Param", "Once", "Event",
  "Require", "Trace", "Computed", "Monitor", "BuilderParam", "Track", "Observed", "ObservedV2",
  "Provider", "Consumer", "PropRef", "StoragePropRef", "LocalStoragePropRef",
]);
const LIFECYCLE_METHODS = new Set([
  "build", "aboutToAppear", "aboutToDisappear", "onPageShow", "onPageHide", "onBackPress",
  "aboutToReuse", "aboutToRecycle", "onDidBuild", "pageTransition",
]);
// 常见的非组件大写标识符，避免污染组件使用统计
const NON_COMPONENT_IDENTIFIERS = new Set([
  "Object", "Array", "String", "Number", "Boolean", "Math", "JSON", "Date", "Promise", "Map",
  "Set", "Error", "RegExp", "Symbol", "BigInt", "Proxy", "Reflect", "Int8Array", "Uint8Array",
  "Float32Array", "Float64Array", "ArrayBuffer", "DataView", "WeakMap", "WeakSet",
]);

function decoratorNames(node) {
  const names = [];
  if (!ts.canHaveDecorators(node)) return names;
  for (const decorator of ts.getDecorators(node) ?? []) {
    const expr = decorator.expression;
    if (ts.isIdentifier(expr)) names.push(expr.text);
    else if (ts.isCallExpression(expr) && ts.isIdentifier(expr.expression)) names.push(expr.expression.text);
  }
  return names;
}

function nameOf(node) {
  if (!node.name) return null;
  if (ts.isIdentifier(node.name) || ts.isStringLiteral(node.name)) return node.name.text;
  return node.name.getText();
}

// AST 解析产不出任何符号且存在语法错误时的兜底：按装饰器模式扫描，
// 置信度显著降低并标记 extraction_mode=pattern（DAT-018）。
function patternFallback(text, relPath, context) {
  const symbols = [];
  const nextSuffix = makeOccurrenceCounter();
  const structRe = /@(Entry|Component|ComponentV2|Reusable|ReusableV2|CustomDialog)\b[\s\S]{0,300}?\bstruct\s+([A-Za-z_$][\w$]*)/g;
  for (const match of text.matchAll(structRe)) {
    symbols.push({
      kind: "component",
      name: match[2],
      decorators: [match[1]],
      line_start: text.slice(0, match.index).split("\n").length,
    });
  }
  const stateRe = new RegExp(
    `@(${[...STATE_DECORATORS].join("|")})\\s*(?:\\([^)]*\\))?\\s+(?:private\\s+|public\\s+|protected\\s+|readonly\\s+|static\\s+)*([A-Za-z_$][\\w$]*)`,
    "g",
  );
  for (const match of text.matchAll(stateRe)) {
    symbols.push({
      kind: "state_variable",
      name: match[2],
      decorators: [match[1]],
      line_start: text.slice(0, match.index).split("\n").length,
    });
  }
  return symbols.map((s) => ({
    ...s,
    symbol_id: stableId(context.repoPath, relPath, "", s.name, s.kind, nextSuffix(`${s.name}\u0000${s.kind}`)),
    file_path: relPath,
    extraction_mode: "pattern",
    symbol_confidence: 0.4,
  }));
}

export function parseSource(relPath, original, context) {
  const { text, applied } = neutralize(original, SOURCE_RULES);
  const sourceFile = ts.createSourceFile(
    relPath.endsWith(".ets") ? relPath.replace(/\.ets$/, ".ts") : relPath,
    text,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TS,
  );
  const diagnostics = (sourceFile.parseDiagnostics ?? []).length;
  const line = (node) => sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line + 1;

  const symbols = [];
  const imports = [];
  const componentUsage = new Map();
  const attributeUsage = new Map();
  // 同一文件内可能出现同名同类符号（例如不同组件各自的 build 方法），
  // symbol_id 必须纳入父级并对重复项追加序号，避免入库时相互覆盖（DAT-024）。
  const nextSuffix = makeOccurrenceCounter();

  function emit(node, kind, name, extra) {
    if (!name) return;
    const parent = extra?.parent;
    symbols.push({
      schema_version: SCHEMA_VERSION,
      symbol_id: stableId(
        context.repoPath,
        relPath,
        parent ?? "",
        name,
        kind,
        nextSuffix(`${parent ?? ""}\u0000${name}\u0000${kind}`),
      ),
      snapshot_id: context.snapshotId,
      repo_path: context.repoPath,
      commit: context.commit,
      file_path: relPath,
      kind,
      name,
      line_start: line(node),
      line_end: sourceFile.getLineAndCharacterOfPosition(node.getEnd()).line + 1,
      authority_level: context.authorityLevel,
      corpus_dialect: context.corpusDialect,
      extraction_mode: diagnostics === 0 ? "tolerant_ast_clean" : "tolerant_ast",
      symbol_confidence: diagnostics === 0 ? 0.9 : 0.7,
      ...extra,
    });
  }

  function visitUsage(node) {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      if (ts.isIdentifier(callee) && /^[A-Z]/.test(callee.text) && !NON_COMPONENT_IDENTIFIERS.has(callee.text)) {
        componentUsage.set(callee.text, (componentUsage.get(callee.text) ?? 0) + 1);
      } else if (ts.isPropertyAccessExpression(callee) && ts.isIdentifier(callee.name)) {
        attributeUsage.set(callee.name.text, (attributeUsage.get(callee.name.text) ?? 0) + 1);
      }
    }
    ts.forEachChild(node, visitUsage);
  }

  function visit(node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const names = [];
      const clause = node.importClause;
      if (clause?.name) names.push(clause.name.text);
      if (clause?.namedBindings) {
        if (ts.isNamedImports(clause.namedBindings)) {
          for (const element of clause.namedBindings.elements) names.push(element.name.text);
        } else if (ts.isNamespaceImport(clause.namedBindings)) {
          names.push(clause.namedBindings.name.text);
        }
      }
      imports.push({ module: node.moduleSpecifier.text, names, line: line(node) });
      return;
    }

    if (ts.isClassDeclaration(node)) {
      const decorators = decoratorNames(node);
      const isComponent = decorators.some((d) => COMPONENT_DECORATORS.has(d));
      const className = nameOf(node);
      emit(node, isComponent ? "component" : "class", className, {
        decorators,
        is_entry: decorators.includes("Entry"),
        is_component_v2: decorators.includes("ComponentV2"),
        is_reusable: decorators.some((d) => d === "Reusable" || d === "ReusableV2"),
      });
      for (const member of node.members) {
        const memberDecorators = decoratorNames(member);
        const memberName = nameOf(member);
        if (!memberName) continue;
        if (ts.isPropertyDeclaration(member)) {
          const stateDecorators = memberDecorators.filter((d) => STATE_DECORATORS.has(d));
          emit(member, stateDecorators.length > 0 ? "state_variable" : "property", memberName, {
            decorators: memberDecorators,
            parent: className,
          });
        } else if (ts.isMethodDeclaration(member)) {
          const kind = memberDecorators.includes("Builder")
            ? "builder"
            : LIFECYCLE_METHODS.has(memberName)
              ? "lifecycle"
              : "method";
          emit(member, kind, memberName, { decorators: memberDecorators, parent: className });
          if (memberName === "build" || memberDecorators.includes("Builder")) visitUsage(member);
        }
      }
      return;
    }

    if (ts.isFunctionDeclaration(node)) {
      const decorators = decoratorNames(node);
      emit(node, decorators.includes("Builder") ? "builder" : "function", nameOf(node), { decorators });
      if (decorators.includes("Builder")) visitUsage(node);
      return;
    }

    ts.forEachChild(node, visit);
  }

  ts.forEachChild(sourceFile, visit);

  let finalSymbols = symbols;
  let mode = diagnostics === 0 ? "tolerant_ast_clean" : "tolerant_ast";
  if (symbols.length === 0 && diagnostics > 0) {
    finalSymbols = patternFallback(original, relPath, context).map((s) => ({
      ...s,
      schema_version: SCHEMA_VERSION,
      snapshot_id: context.snapshotId,
      repo_path: context.repoPath,
      commit: context.commit,
      authority_level: context.authorityLevel,
      corpus_dialect: context.corpusDialect,
    }));
    mode = "pattern";
  }

  return {
    records: {
      symbols: finalSymbols,
      usages: [
        {
          schema_version: SCHEMA_VERSION,
          snapshot_id: context.snapshotId,
          repo_path: context.repoPath,
          file_path: relPath,
          extraction_mode: mode,
          parse_diagnostics: diagnostics,
          imports,
          component_usage: Object.fromEntries([...componentUsage].sort((a, b) => b[1] - a[1])),
          attribute_usage: Object.fromEntries([...attributeUsage].sort((a, b) => b[1] - a[1]).slice(0, 60)),
        },
      ],
    },
    diagnostics: { count: diagnostics, first: [] },
    neutralization: applied,
    lines: sourceFile.getLineStarts().length,
    mode,
  };
}
