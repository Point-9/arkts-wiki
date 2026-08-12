import type { ReactNode } from "react";
import { Link, useParams } from "react-router-dom";

import { ApiRequestError, getSymbol } from "../api/client";
import {
  readBoolean,
  readNullableString,
  readNumber,
  readRecord,
  readRecords,
  readString,
} from "../api/records";
import { EmptyState } from "../components/EmptyState";
import { MarkdownContent } from "../components/MarkdownContent";
import { PageHeader, Panel, Skeleton } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";
import { useRemote } from "../hooks/useRemote";

const DEMO_SYMBOL: Record<string, unknown> = {};

export function SymbolPage() {
  const { symbolId } = useParams<{ symbolId: string }>();
  const isDemo = !symbolId || symbolId === "demo";
  const { data, error, loading, reload } = useRemote(
    async () => (isDemo ? DEMO_SYMBOL : getSymbol(symbolId)),
    [symbolId, isDemo],
  );

  if (isDemo) {
    return (
      <div data-testid="symbol-page">
        <PageHeader
          eyebrow="组件与规范"
          title="符号详情"
          description="请从搜索结果打开组件、API、装饰器或规范符号。"
        />
        <EmptyState
          kind="empty"
          title="尚未选择符号"
          description="符号详情会按版本分组展示声明签名、提取方式和关联资料。"
          action={<Link className="button primary" to="/">前往文档搜索</Link>}
        />
      </div>
    );
  }

  if (loading) {
    return (
      <div data-testid="symbol-page" aria-busy="true">
        <PageHeader eyebrow="组件与规范" title="正在读取符号" description={symbolId} />
        <Panel><Skeleton rows={7} /></Panel>
      </div>
    );
  }

  if (error) {
    const kind = errorKind(error);
    return (
      <div data-testid="symbol-page">
        <PageHeader eyebrow="组件与规范" title="符号读取失败" description={symbolId} />
        <EmptyState
          kind={kind}
          title={kind === "not-found" ? "未找到该符号" : undefined}
          description={safeErrorMessage(error)}
          action={kind === "not-found"
            ? <Link className="button secondary" to="/">返回搜索</Link>
            : <button className="button secondary" type="button" onClick={reload}>重试</button>}
        />
      </div>
    );
  }

  if (!data) {
    return (
      <div data-testid="symbol-page">
        <PageHeader eyebrow="组件与规范" title="符号详情" description={symbolId} />
        <EmptyState kind="unavailable" />
      </div>
    );
  }

  return <SymbolRecordView symbol={data} requestedId={symbolId} />;
}

function SymbolRecordView({
  symbol,
  requestedId,
}: {
  symbol: Record<string, unknown>;
  requestedId: string;
}) {
  const metadata = readRecord(symbol, "metadata") ?? {};
  const versions = readRecords(symbol, "versions") ?? [];
  const related = readRecords(symbol, "related") ?? [];
  const document = readRecord(symbol, "document");
  const symbolId = readString(symbol, "symbol_id") ?? requestedId;
  const name = readNullableString(symbol, "name")
    ?? readNullableString(metadata, "name")
    ?? "未命名符号";
  const kind = readNullableString(metadata, "kind");
  const signature = readNullableString(metadata, "signature");
  const description = readNullableString(metadata, "description");
  const extractionMode = readNullableString(metadata, "extraction_mode");
  const snapshotUrl = readNullableString(metadata, "snapshot_url");
  const groupedVersions = groupVersions(versions);

  return (
    <div className="symbol-page" data-testid="symbol-page">
      <PageHeader
        eyebrow={kind ? `组件与规范 · ${kind}` : "组件与规范"}
        title={name}
        description={readNullableString(metadata, "qualified_name") ?? `symbol_id · ${symbolId}`}
        actions={snapshotUrl
          ? <SafeAnchor className="button secondary" href={snapshotUrl}>打开内部固定链接</SafeAnchor>
          : undefined}
      />

      <div className="status-row" aria-label="符号治理状态">
        <SymbolStatusBadges metadata={metadata} />
      </div>

      {extractionMode && extractionMode !== "declaration" ? (
        <div className="symbol-provenance-warning" role="note" data-testid="symbol-extraction-warning">
          {extractionMode === "pattern"
            ? "该符号来自模式降级抽取；展示内容不得视为官方声明签名。"
            : "该符号来自容错解析；请结合来源与置信度核对，不把它伪装成完整声明事实。"}
        </div>
      ) : null}

      <div className="symbol-layout">
        <main className="symbol-main">
          <Panel title="定义与签名" description="声明文件是签名事实源；空值和降级提取不会被页面补写。">
            <div className="symbol-definition" data-testid="symbol-definition">
              {description
                ? <MarkdownContent>{description}</MarkdownContent>
                : <p className="missing-value">定义说明尚未提供</p>}
              <h3>签名</h3>
              {signature
                ? <pre className="signature-block"><code>{signature}</code></pre>
                : <p className="missing-value">签名尚未提供</p>}
            </div>
            <div className="truth-grid">
              <TruthField label="符号种类" value={kind} />
              <TruthField label="限定名称" value={readNullableString(metadata, "qualified_name")} />
              <TruthField label="父级限定名称" value={readNullableString(metadata, "parent_qualified_name")} />
              <TruthField label="提取方式" value={extractionMode ? extractionModeLabel(extractionMode) : null} testId="symbol-extraction-mode" />
              <TruthField label="符号置信度" value={formatConfidence(readNumber(metadata, "symbol_confidence"))} testId="symbol-confidence" />
              <TruthField label="权威等级" value={readNullableString(metadata, "authority_level")} />
            </div>
          </Panel>

          <Panel title="版本分组" description="同名重载与跨版本声明保留为独立事实，不合并签名。">
            {groupedVersions.length > 0 ? (
              <div className="version-groups" data-testid="symbol-version-groups">
                {groupedVersions.map(([group, records]) => (
                  <section className="version-group" key={group}>
                    <header>
                      <h3>{group}</h3>
                      <span>{records.length} 个声明 / 重载</span>
                    </header>
                    <ul>
                      {records.map((record, index) => (
                        <VersionRecord record={record} key={readString(record, "symbol_id") ?? `${group}-${index}`} />
                      ))}
                    </ul>
                  </section>
                ))}
              </div>
            ) : (
              <EmptyState kind="empty" title="暂无版本分组" description="当前响应没有同名版本或重载记录。" />
            )}
          </Panel>

          <RelatedRecords
            records={related}
            currentIds={[
              symbolId,
              readNullableString(metadata, "qualified_name"),
              readNullableString(metadata, "name"),
            ].filter((value): value is string => Boolean(value))}
          />
        </main>

        <aside className="symbol-sidebar">
          <ApplicabilityFacts metadata={metadata} />
          <SourceFacts metadata={metadata} />
          <LinkedDocument document={document} />
        </aside>
      </div>
    </div>
  );
}

function VersionRecord({ record }: { record: Record<string, unknown> }) {
  const id = readString(record, "symbol_id");
  const signature = readNullableString(record, "signature");
  const isCurrent = readBoolean(record, "is_current");
  const deprecatedSince = readNullableString(record, "deprecated_since");
  const useInstead = readNullableString(record, "use_instead");
  const snapshot = readNullableString(record, "snapshot_url");

  return (
    <li className="version-record" data-current={isCurrent || undefined} data-testid="symbol-version-record">
      <div className="version-record__header">
        <strong>{id ? <Link to={`/symbols/${encodeURIComponent(id)}`}>{id}</Link> : "symbol_id 尚未提供"}</strong>
        {isCurrent ? <span className="current-marker" data-kind="current-symbol">当前条目</span> : null}
        {deprecatedSince ? <StatusBadge kind="deprecated" /> : null}
      </div>
      {signature
        ? <pre className="signature-block"><code>{signature}</code></pre>
        : <p className="missing-value">签名尚未提供</p>}
      <div className="truth-grid">
        <TruthField label="API Level" value={readNumber(record, "api_level")} />
        <TruthField label="原始版本" value={readNullableString(record, "since_version_text")} />
        <TruthField label="版本方案" value={readNullableString(record, "since_version_scheme")} />
        <TruthField label="ArkTS 版本" value={readNullableString(record, "arkts_language_version")} />
        <TruthField label="运行时形态" value={readNullableString(record, "runtime_flavor")} />
        <TruthField label="版本判定" value={readNullableString(record, "version_status")} />
        <TruthField label="提取方式" value={readNullableString(record, "extraction_mode")} />
        <TruthField label="符号置信度" value={formatConfidence(readNumber(record, "symbol_confidence"))} />
        <TruthField label="废弃版本" value={deprecatedSince} />
        <TruthField
          label="建议替代项"
          value={useInstead
            ? <Link to={`/?q=${encodeURIComponent(useInstead)}`}>{useInstead}</Link>
            : null}
        />
      </div>
      {snapshot ? <SafeAnchor href={snapshot}>打开内部固定链接</SafeAnchor> : <span>固定链接尚未提供</span>}
    </li>
  );
}

function ApplicabilityFacts({ metadata }: { metadata: Record<string, unknown> }) {
  return (
    <Panel title="适用版本与状态">
      <div className="truth-grid">
        <TruthField label="API Level" value={readNumber(metadata, "api_level")} />
        <TruthField label="声明原始版本" value={readNullableString(metadata, "since_version_text") ?? readNullableString(metadata, "since")} />
        <TruthField label="版本方案" value={readNullableString(metadata, "since_version_scheme")} />
        <TruthField label="ArkTS 版本" value={readNullableString(metadata, "arkts_language_version")} />
        <TruthField label="ArkTS 版本证据" value={readNullableString(metadata, "arkts_language_version_evidence")} />
        <TruthField label="运行时形态" value={readNullableString(metadata, "runtime_flavor")} />
        <TruthField label="版本判定" value={readNullableString(metadata, "version_status")} />
        <TruthField label="废弃自" value={readNullableString(metadata, "deprecated_since")} />
        <TruthField
          label="建议替代项"
          value={symbolSearchLink(readNullableString(metadata, "use_instead"))}
        />
        <TruthField label="SysCap" value={readNullableString(metadata, "syscap")} />
        <TruthField label="System API" value={readBooleanish(metadata, "is_system_api")} />
        <TruthField label="跨平台" value={readBooleanish(metadata, "is_crossplatform")} />
        <TruthField label="Atomic Service" value={readBooleanish(metadata, "is_atomicservice")} />
        <TruthField label="Form" value={readBooleanish(metadata, "is_form")} />
        <TruthField label="ArkTS 标签" value={readNullableString(metadata, "arkts_tag")} />
        <TruthField label="语料口径" value={dialectLabel(readNullableString(metadata, "corpus_dialect"))} />
      </div>
    </Panel>
  );
}

function SourceFacts({ metadata }: { metadata: Record<string, unknown> }) {
  const snapshot = readNullableString(metadata, "snapshot_url");
  const upstream = readNullableString(metadata, "upstream_url");
  const lineStart = readNumber(metadata, "line_start");
  const lineEnd = readNumber(metadata, "line_end");
  return (
    <Panel title="声明来源">
      <div className="truth-grid">
        <TruthField label="仓库 / 来源命名空间" value={readNullableString(metadata, "repo_path")} />
        <TruthField label="来源内文件路径" value={readNullableString(metadata, "file_path")} />
        <TruthField label="代码行" value={formatRange(lineStart, lineEnd, "L")} />
        <TruthField
          label="内部固定链接"
          value={snapshot ? <SafeAnchor href={snapshot}>打开内部固定链接</SafeAnchor> : null}
          testId="symbol-snapshot-url"
        />
        <TruthField
          label="上游原文链接"
          value={upstream ? <SafeAnchor href={upstream} external>打开上游原文链接</SafeAnchor> : null}
          testId="symbol-upstream-url"
        />
      </div>
    </Panel>
  );
}

function LinkedDocument({ document }: { document: Record<string, unknown> | undefined }) {
  return (
    <Panel title="关联文档" description="声明事实与解释文档分别保存，并通过稳定 ID 关联。">
      {document ? (
        <div className="linked-document" data-testid="symbol-document">
          {readString(document, "document_id") ? (
            <Link to={`/documents/${encodeURIComponent(readString(document, "document_id") as string)}`}>
              {readNullableString(document, "title") ?? readString(document, "document_id")}
            </Link>
          ) : <strong>{readNullableString(document, "title") ?? "文档 ID 尚未提供"}</strong>}
          <TruthField label="语言" value={readNullableString(document, "language")} />
          <TruthField
            label="内部固定链接"
            value={readNullableString(document, "snapshot_url")
              ? <SafeAnchor href={readString(document, "snapshot_url") as string}>打开内部固定链接</SafeAnchor>
              : null}
          />
        </div>
      ) : <EmptyState kind="empty" title="关联文档尚未提供" description="当前符号没有已解析的解释文档关系。" />}
    </Panel>
  );
}

function RelatedRecords({
  records,
  currentIds,
}: {
  records: Record<string, unknown>[];
  currentIds: string[];
}) {
  return (
    <Panel title="关联规范、示例、迁移与故障资料" description="关系的证据与置信度原样展示。">
      {records.length > 0 ? (
        <ul className="linked-records" data-testid="symbol-related">
          {records.map((record, index) => {
            const relationId = readString(record, "relation_id") ?? `relation-${index}`;
            const kind = readNullableString(record, "kind");
            const target = otherRelationEnd(record, currentIds);
            const href = relationHref(kind, target);
            return (
              <li key={relationId}>
                <div>
                  <strong>{href && target ? <Link to={href}>{target}</Link> : target ?? "关联目标尚未提供"}</strong>
                  <span>{kind ?? "关系类型尚未提供"}</span>
                  {readNullableString(record, "evidence") ? <p>{readNullableString(record, "evidence")}</p> : null}
                </div>
                <div className="relation-facts">
                  <TruthField label="置信度" value={formatConfidence(readNumber(record, "confidence"))} />
                  <TruthField label="解析状态" value={readNullableString(record, "resolution")} />
                </div>
              </li>
            );
          })}
        </ul>
      ) : <EmptyState kind="empty" title="暂无关联资料" description="当前没有可展示的结构化关系。" />}
    </Panel>
  );
}

function SymbolStatusBadges({ metadata }: { metadata: Record<string, unknown> }) {
  const deprecatedSince = readNullableString(metadata, "deprecated_since");
  const authority = readNullableString(metadata, "authority_level");
  const dialect = readNullableString(metadata, "corpus_dialect");
  const versionStatus = readNullableString(metadata, "version_status");
  const extractionMode = readNullableString(metadata, "extraction_mode");
  const isCandidate = authority === "C" || versionStatus === "explicit_unparsed";

  if (!deprecatedSince && !isCandidate && dialect !== "community" && authority !== "G" && !extractionMode) {
    return <StatusBadge kind={null} />;
  }
  return (
    <>
      {deprecatedSince ? <StatusBadge kind="deprecated" /> : null}
      {isCandidate ? <StatusBadge kind="candidate" /> : null}
      {dialect === "community" ? <StatusBadge kind="community" /> : null}
      {authority === "G" ? <StatusBadge kind="ai-draft" /> : null}
      {extractionMode === "declaration"
        ? <span className="fact-marker" data-kind="declaration">声明文件事实</span>
        : null}
      {extractionMode === "tolerant_ast" || extractionMode === "pattern"
        ? <StatusBadge kind="experimental" label="降级提取" />
        : null}
    </>
  );
}

function groupVersions(records: Record<string, unknown>[]) {
  const groups = new Map<string, Record<string, unknown>[]>();
  for (const record of records) {
    const label = versionGroupLabel(record);
    const values = groups.get(label) ?? [];
    values.push(record);
    groups.set(label, values);
  }
  return [...groups.entries()];
}

function versionGroupLabel(record: Record<string, unknown>) {
  const apiLevel = readNumber(record, "api_level");
  const rawVersion = readNullableString(record, "since_version_text");
  const arkts = readNullableString(record, "arkts_language_version");
  const runtime = readNullableString(record, "runtime_flavor");
  const parts = [
    apiLevel === undefined ? rawVersion ? `版本 ${rawVersion}` : "API Level 未知" : `API ${apiLevel}`,
    arkts ? `ArkTS ${arkts}` : null,
    runtime,
  ].filter((value): value is string => Boolean(value));
  return parts.join(" · ");
}

function symbolSearchLink(value: string | null | undefined): ReactNode {
  return value ? <Link to={`/?q=${encodeURIComponent(value)}`}>{value}</Link> : null;
}

function otherRelationEnd(record: Record<string, unknown>, currentIds: string[]) {
  const source = readNullableString(record, "source");
  const target = readNullableString(record, "target");
  if (source && currentIds.includes(source)) return target ?? undefined;
  if (target && currentIds.includes(target)) return source ?? undefined;
  return target ?? source ?? undefined;
}

function relationHref(kind: string | null | undefined, target: string | undefined) {
  if (!target) return undefined;
  const normalizedKind = kind?.toLowerCase() ?? "";
  if (target.startsWith("symbol:")) return `/?q=${encodeURIComponent(target.slice("symbol:".length))}`;
  if (target.startsWith("document:")) return `/documents/${encodeURIComponent(target.slice("document:".length))}`;
  if (["document", "spec", "example", "migration", "fault", "guide", "reference"].some((token) => normalizedKind.includes(token))) {
    return `/documents/${encodeURIComponent(target)}`;
  }
  if (normalizedKind.includes("symbol") || normalizedKind.includes("alias") || normalizedKind.includes("use")) {
    return /^[a-f0-9]{24}$/i.test(target)
      ? `/symbols/${encodeURIComponent(target)}`
      : `/?q=${encodeURIComponent(target)}`;
  }
  return undefined;
}

function SafeAnchor({
  href,
  external = false,
  className,
  children,
}: {
  href: string;
  external?: boolean;
  className?: string;
  children: ReactNode;
}) {
  const safe = safeHref(href);
  if (!safe) return <span className={className}>链接格式无效（{href}）</span>;
  return (
    <a className={className} href={safe} target={external ? "_blank" : undefined} rel={external ? "noreferrer" : undefined}>
      {children}
    </a>
  );
}

function extractionModeLabel(value: string) {
  const labels: Record<string, string> = {
    declaration: "声明文件精确解析（declaration）",
    tolerant_ast: "容错 AST（tolerant_ast）",
    pattern: "模式降级抽取（pattern）",
  };
  return labels[value] ?? value;
}

function formatConfidence(value: number | undefined) {
  if (value === undefined) return null;
  return `${Math.round(value * 1000) / 10}%`;
}

function readBooleanish(record: Record<string, unknown>, key: string) {
  const booleanValue = readBoolean(record, key);
  if (booleanValue !== undefined) return booleanValue;
  const numericValue = readNumber(record, key);
  return numericValue === undefined ? undefined : numericValue !== 0;
}

function formatRange(start: number | undefined, end: number | undefined, prefix = "") {
  if (start === undefined) return null;
  return `${prefix}${start}${end !== undefined && end !== start ? `–${prefix}${end}` : ""}`;
}

function dialectLabel(value: string | null | undefined) {
  if (!value) return null;
  const labels: Record<string, string> = {
    openharmony: "OpenHarmony",
    harmonyos: "HarmonyOS",
    arkui_x: "ArkUI-X",
    community: "社区口径",
  };
  return labels[value] ? `${labels[value]}（${value}）` : value;
}

function safeHref(value: string) {
  if (/^https?:\/\//i.test(value) || value.startsWith("#")) return value;
  if (value.startsWith("/") && !value.startsWith("//")) return value;
  return undefined;
}

function errorKind(error: Error): "not-found" | "forbidden" | "unavailable" {
  if (error instanceof ApiRequestError && error.status === 404) return "not-found";
  if (error instanceof ApiRequestError && (error.status === 401 || error.status === 403)) return "forbidden";
  return "unavailable";
}

function safeErrorMessage(error: Error) {
  if (error instanceof ApiRequestError) {
    if (error.status === 404) return "该 symbol_id 不存在或当前快照中不可见。";
    if (error.status === 401 || error.status === 403) return "当前身份无权读取该符号。";
    return `符号服务返回 HTTP ${error.status}，未展示内部错误细节。`;
  }
  return "符号服务当前不可用，请稍后重试。";
}
