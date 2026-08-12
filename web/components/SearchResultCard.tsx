import { ArrowUpRight, Boxes, ChevronRight, FileText, GitCommit, Layers3, MapPin } from "lucide-react";
import { Link } from "react-router-dom";

import type { Hit } from "../api/search.generated";
import { stripHtmlComments } from "../utils/displayText";
import { StatusBadge } from "./StatusBadge";
import { TruthField } from "./TruthField";

export function SearchResultCard({ hit, cluster, exploratory = false }: {
  hit: Hit;
  cluster?: Record<string, unknown>;
  exploratory?: boolean;
}) {
  const title = hit.title || hit.symbol_name || "未命名条目";
  const detailLink = hit.result_kind === "symbol" && hit.symbol_id
    ? `/symbols/${encodeURIComponent(hit.symbol_id)}`
    : hit.document_id
      ? `/documents/${encodeURIComponent(hit.document_id)}`
      : undefined;
  const location = formatLocator(hit.locator);
  const snippet = stripHtmlComments(hit.snippet ?? "").trim();

  return (
    <article className={`result-card ${exploratory ? "exploratory-card" : ""}`} data-result-kind={hit.result_kind}>
      <div className="result-kind-icon" aria-hidden="true">
        {hit.result_kind === "symbol" ? <Boxes size={18} /> : <FileText size={18} />}
      </div>
      <div className="result-content">
        <header className="result-header">
          <div>
            <div className="result-overline">
              <span>{hit.result_kind === "symbol" ? "组件 / API" : hit.doc_type || "文档"}</span>
              {hit.authority_level ? <span>权威 {hit.authority_level}</span> : <span>权威等级未提供</span>}
              <span>{hit.language || "语言未知"}</span>
              {hit.result_kind === "chunk" && typeof hit.document_match_count === "number" && hit.document_match_count > 1
                ? <span className="document-match-count" data-testid="document-match-count">本次命中 {hit.document_match_count} 处</span>
                : null}
            </div>
            <h2>{detailLink ? <Link to={detailLink}>{title}</Link> : title}</h2>
            <p className="section-path"><MapPin size={12} />{formatStructuredText(hit.section_path) || location || "命中位置尚未提供"}</p>
          </div>
          <div className="result-statuses">
            <StatusBadge kind={statusKind(hit)} />
            {hit.corpus_dialect === "community" ? <StatusBadge kind="community" /> : null}
            {hit.source_kind === "ai_draft" ? <StatusBadge kind="ai-draft" /> : null}
          </div>
        </header>

        {hit.signature ? <pre className="signature-preview"><code>{hit.signature}</code></pre> : null}
        <p className="result-snippet">{snippet || "摘要尚未提供。"}</p>
        {hit.highlights.length ? (
          <div className="highlight-row" aria-label="命中高亮">
            {hit.highlights.slice(0, 6).map((highlight, index) => <mark key={`${highlight}-${index}`}>{highlight}</mark>)}
          </div>
        ) : null}

        <div className="result-facts">
          <TruthField label="平台" value={hit.platforms?.join(" · ")} />
          <TruthField label="API / ArkTS" value={[formatStructuredText(hit.api_level_range), hit.arkts_language_version].filter(Boolean).join(" · ") || null} />
          <TruthField label="版本证据" value={hit.version_evidence || hit.arkts_language_version_evidence} />
          <TruthField label="许可状态" value={hit.license_status} variant="approval" />
          <TruthField label="外部来源" value={hit.upstream_url_status} variant="upstream-status" />
          <TruthField label="索引时间" value={hit.timestamps.indexed_at} />
        </div>

        <footer className="result-footer">
          <div className="source-line">
            <span className="tag">{sourceLabel(hit.source_kind)}</span>
            <span className="mono">{hit.repo_path || hit.source_id || "来源标识尚未提供"}</span>
            {hit.source_commit ? <span className="commit"><GitCommit size={12} />{hit.source_commit.slice(0, 10)}</span> : null}
          </div>
          <div className="result-actions">
            {hit.snapshot_url ? <a href={hit.snapshot_url} target="_blank" rel="noreferrer">内部固定链接 <ArrowUpRight size={12} /></a> : null}
            {detailLink ? <Link to={detailLink}>阅读详情 <ChevronRight size={12} /></Link> : null}
          </div>
        </footer>

        {hit.match_reason || hit.dedup_cluster_id ? (
          <details className="disclosure result-disclosure">
            <summary>为何命中与去重信息</summary>
            <div className="disclosure-body">
              <TruthField label="命中原因" value={hit.match_reason} />
              <TruthField label="召回通道" value={hit.recall_channels.join(" · ")} />
              <TruthField label="去重簇" value={hit.dedup_cluster_id} />
              <TruthField label="主条目" value={hit.is_primary === null ? null : hit.is_primary ? "是" : "否"} />
              {cluster ? <ClusterMembers cluster={cluster} /> : hit.dedup_cluster_id ? <p className="helper">簇成员尚未从目录载入。</p> : null}
            </div>
          </details>
        ) : null}
      </div>
    </article>
  );
}

function ClusterMembers({ cluster }: { cluster: Record<string, unknown> }) {
  const members = Array.isArray(cluster.members) ? cluster.members.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object") : [];
  return (
    <div className="cluster-members">
      <div className="cluster-heading"><Layers3 size={14} />镜像与历史版本 · {members.length} 项</div>
      {members.map((member, index) => (
        <div className="cluster-member" key={String(member.document_id || index)}>
          <span>{String(member.title || member.document_id || "未命名成员")}</span>
          <StatusBadge kind={member.is_primary ? "active" : "neutral"} label={member.is_primary ? "主条目" : "簇成员"} />
        </div>
      ))}
    </div>
  );
}

function statusKind(hit: Hit) {
  if (hit.lifecycle_state === "deprecated") return "deprecated";
  if (["stale", "outdated"].includes(hit.lifecycle_state || "")) return "outdated";
  if (["candidate", "experimental"].includes(hit.lifecycle_state || "") || hit.version_status === "explicit_unparsed") return "candidate";
  return hit.lifecycle_state || "unknown";
}

function sourceLabel(kind: Hit["source_kind"]) {
  if (!kind) return "来源未知";
  return ({ git: "Git 来源", file_external: "外部文件", manual_external: "人工外部", manual_internal: "内部原创", ai_draft: "AI 草稿" } as const)[kind] || "来源未知";
}

function formatLocator(locator: Hit["locator"]) {
  if (locator.line_start !== null) return `L${locator.line_start}${locator.line_end && locator.line_end !== locator.line_start ? `–${locator.line_end}` : ""}`;
  if (locator.page !== null) return `物理页 ${locator.page}${locator.printed_page ? ` · 印刷页 ${locator.printed_page}` : ""}`;
  return locator.anchor;
}

function formatStructuredText(value: string | null) {
  if (!value) return null;
  if (!value.trim().startsWith("[")) return value;
  try {
    const parsed: unknown = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.map(String).join(" › ") : value;
  } catch {
    return value;
  }
}
