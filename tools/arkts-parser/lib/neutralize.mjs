// ArkTS 相对 TypeScript 的语法扩展中和。
//
// 不变式：**全部替换必须保持文本长度不变**，因此行号、列号与字节偏移仍指向原始文件，
// 抽取出的定位信息可直接用于溯源。任何新增或修改规则都必须提升对应的版本号，
// 因为版本号参与解析缓存键，不提升会导致旧结果被错误复用。

export const DECLARATION_NEUTRALIZATION_VERSION = "arkts12-neutralize-1.3.0";
export const SOURCE_NEUTRALIZATION_VERSION = "arkts-source-neutralize-1.0.0";

// ArkTS 1.2 注解声明必然紧跟 export/declare；JSDoc 中的 @interface 标签前缀是 `*`，不会命中。
const ANNOTATION_DECL_PATTERN = /(\b(?:export|declare)\s+)@interface(?=\s+[A-Za-z_$])/g;

export const DECLARATION_RULES = [
  {
    id: "export_default_declare",
    note: "ArkTS 1.2 允许 export default declare class，TypeScript 不允许",
    pattern: /(\bexport\s+)default(\s+declare\b)/g,
    captures: 2,
  },
  {
    id: "interface_default_method",
    note: "ArkTS 1.2 接口默认方法修饰符 default",
    pattern: /(^[ \t]*)default(?=[ \t]+[A-Za-z_$])/gm,
    captures: 1,
  },
  {
    id: "struct_declaration",
    note: "ArkUI 组件 DSL 的 struct 声明，按类声明解析（struct 与 class+空格 同为 6 字符）",
    pattern: /(\b(?:declare|export)\s+)struct(?=\s+[A-Za-z_$])/g,
    captures: 1,
    replacement: "class ",
  },
  {
    id: "annotation_declaration",
    note: "ArkTS 1.2 注解声明 @interface（即 @Entry/@Component/@Builder 等装饰器的定义处），按接口声明解析（@interface 与 interface+空格 同为 10 字符）",
    pattern: ANNOTATION_DECL_PATTERN,
    captures: 1,
    replacement: "interface ",
  },
];

export const SOURCE_RULES = [
  {
    id: "struct_declaration_bare",
    note: "ArkUI 组件 struct 声明（工程代码中通常无 export/declare 前缀），按类声明解析",
    pattern: /\bstruct(?=\s+[A-Za-z_$])/g,
    captures: 0,
    replacement: "class ",
  },
  {
    id: "export_default_declare",
    note: "ArkTS 1.2 的 export default declare",
    pattern: /(\bexport\s+)default(\s+declare\b)/g,
    captures: 2,
    replacement: "       ",
  },
];

// 记录哪些名字原本是 @interface 声明，以便把符号种类从 interface 矫正为 annotation
const ANNOTATION_NAME_RE = /\b(?:export|declare)\s+@interface\s+([A-Za-z_$][\w$]*)/g;

export function annotationNamesOf(text) {
  const names = new Set();
  for (const match of text.matchAll(ANNOTATION_NAME_RE)) names.add(match[1]);
  return names;
}

export function neutralize(text, rules) {
  const applied = {};
  let out = text;
  for (const rule of rules) {
    const filler = rule.replacement ?? " ".repeat("default".length);
    out = out.replace(rule.pattern, (...args) => {
      // args = [match, ...captures, offset, wholeString[, groups]]
      // 必须按声明的 captures 数量切片：无捕获组时 args[1] 是 offset 而非捕获内容。
      const captured = args.slice(1, 1 + (rule.captures ?? 0));
      applied[rule.id] = (applied[rule.id] ?? 0) + 1;
      return `${captured[0] ?? ""}${filler}${captured[1] ?? ""}`;
    });
  }
  if (out.length !== text.length) {
    throw new Error("语法中和改变了文本长度，定位信息将失效");
  }
  return { text: out, applied };
}
