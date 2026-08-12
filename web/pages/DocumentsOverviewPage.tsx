import {
  AlertTriangle,
  ArrowRight,
  BookOpen,
  ChevronLeft,
  ChevronRight,
  FileText,
  Folder,
  Globe2,
  Languages,
  RefreshCw,
  Search,
} from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";

import { getOverview, getOverviewCategory } from "../api/client";
import {
  readNullableString,
  readNumber,
  readRecords,
  readString,
} from "../api/records";
import { EmptyState } from "../components/EmptyState";
import { ErrorPanel, PageHeader, Panel, Skeleton } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { useRemote } from "../hooks/useRemote";

const INTEGER = new Intl.NumberFormat("zh-CN");
const PAGE_SIZE = 50;

export function DocumentsOverviewPage() {
  const [language, setLanguage] = useState("zh-CN");
  const [reloadToken, setReloadToken] = useState(0);
  const remote = useRemote(async () => {
    const payload = await getOverview(language);
    if (!readRecords(payload, "categories")) {
      throw new TypeError("GET /v1/overview 未返回有效的 categories[]");
    }
    return payload;
  }, [language, reloadToken]);

  const categories = remote.data ? readRecords(remote.data, "categories") ?? [] : [];
  const documentCount = remote.data ? readNumber(remote.data, "document_count") : undefined;
  const recordCount = remote.data ? readNumber(remote.data, "record_count") : undefined;
  const collapsedTranslations = remote.data
    ? readNumber(remote.data, "collapsed_translations")
    : undefined;

  const reloadAll = () => {
    setReloadToken((value) => value + 1);
  };

  return (
    <div className="documents-overview-page" data-testid="documents-overview-page">
      <PageHeader
        eyebrow="Browse · document overview"
        title="文档总览"
        description="严格按两层浏览：一级类别下面直接列出具体文档。类别顺序、文档计数与语言代表均由总览接口决定。"
        actions={
          <>
            <label className="overview-language-control">
              <Languages size={14} aria-hidden="true" />
              <span>代表语言</span>
              <select
                className="select"
                aria-label="目录语言"
                value={language}
                onChange={(event) => setLanguage(event.target.value)}
              >
                <option value="zh-CN">简体中文</option>
                <option value="en">English</option>
              </select>
            </label>
            <button className="button secondary" type="button" onClick={reloadAll}>
              <RefreshCw size={14} aria-hidden="true" />
              重新读取
            </button>
          </>
        }
      />

      <section className="overview-contract-note" data-testid="overview-contract-note">
        <Globe2 size={19} aria-hidden="true" />
        <div>
          <strong>中英文版本已经折叠为同一篇逻辑文档</strong>
          <p>
            切换代表语言不会改变类别或篇数；没有所选语言时会显示现有版本，并保留其真实 language 值。其他语言版本在文档行内可直接打开。
          </p>
        </div>
      </section>

      <div className="wiki-overview-metrics" aria-label="总览计数口径">
        <MetricCard
          label="逻辑文档"
          value={overviewMetric(remote.loading, remote.error, documentCount)}
          foot="中英文折叠后的总览篇数"
        />
        <MetricCard
          label="原始记录"
          value={overviewMetric(remote.loading, remote.error, recordCount)}
          foot="documents 表中的语言版本记录"
        />
        <MetricCard
          label="已折叠翻译"
          value={overviewMetric(remote.loading, remote.error, collapsedTranslations)}
          foot="record_count − document_count"
        />
        <MetricCard
          label="一级类别"
          value={remote.loading ? "读取中" : remote.error ? "读取失败" : formatInteger(categories.length)}
          foot="完全按接口数组顺序显示"
        />
      </div>

      <Panel
        className="overview-directory-panel"
        title="全部文档"
        description="展开类别即可查看具体文档；文档节点本身不可再展开。"
        action={<span className="tag"><BookOpen size={12} aria-hidden="true" />严格两层</span>}
      >
        {remote.loading ? <Skeleton rows={8} /> : null}
        {remote.error ? (
          <div className="panel-body"><ErrorPanel error={remote.error} retry={remote.reload} /></div>
        ) : null}
        {!remote.loading && !remote.error && categories.length === 0 ? (
          <EmptyState
            kind="empty"
            title="总览没有返回类别"
            description="categories[] 当前为空；这不等于原始 documents 表没有记录。"
          />
        ) : null}
        {!remote.loading && !remote.error && categories.length > 0 ? (
          <div className="overview-category-list" data-testid="documents-directory">
            {categories.map((category, index) => (
              <OverviewCategory
                key={readString(category, "category") ?? `category-${index}`}
                category={category}
                language={language}
                reloadToken={reloadToken}
              />
            ))}
          </div>
        ) : null}
      </Panel>
    </div>
  );
}

function OverviewCategory({
  category,
  language,
  reloadToken,
}: {
  category: Record<string, unknown>;
  language: string;
  reloadToken: number;
}) {
  const navigate = useNavigate();
  const categoryKey = readString(category, "category") ?? "";
  const title = (readString(category, "title") ?? categoryKey) || "类别名称未提供";
  const declaredCount = readNumber(category, "document_count");
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const [query, setQuery] = useState("");
  const pageRemote = useRemote(async () => {
    if (!open) return { documents: [] } as Record<string, unknown>;
    if (!categoryKey) throw new TypeError("总览类别缺少 category 键");
    const payload = await getOverviewCategory(categoryKey, {
      language,
      limit: PAGE_SIZE,
      offset,
    });
    if (!readRecords(payload, "documents")) {
      throw new TypeError(`GET /v1/overview/${categoryKey} 未返回有效的 documents[]`);
    }
    return payload;
  }, [open, categoryKey, language, offset, reloadToken]);

  useEffect(() => {
    setOffset(0);
  }, [categoryKey, language]);

  const documents = pageRemote.data
    ? readRecords(pageRemote.data, "documents") ?? []
    : [];
  const total = pageRemote.data ? readNumber(pageRemote.data, "total") : undefined;
  const pageLimit = pageRemote.data ? readNumber(pageRemote.data, "limit") ?? PAGE_SIZE : PAGE_SIZE;
  const start = documents.length > 0 ? offset + 1 : 0;
  const end = offset + documents.length;
  const hasPrevious = offset > 0;
  const hasNext = total !== undefined
    ? end < total
    : documents.length === pageLimit;
  const countsDisagree = total !== undefined
    && declaredCount !== undefined
    && total !== declaredCount;

  const searchCategory = (event: FormEvent) => {
    event.preventDefault();
    const text = query.trim();
    if (!text || !categoryKey) return;
    const params = new URLSearchParams({
      q: text,
      doc_type: categoryKey,
      run: "1",
    });
    navigate(`/?${params.toString()}`);
  };

  return (
    <details
      className="overview-category"
      data-testid="overview-category"
      data-category={categoryKey}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        <span className="overview-category__icon"><Folder size={17} aria-hidden="true" /></span>
        <span className="overview-category__title">
          <strong>{title}</strong>
          <small className="mono">{categoryKey || "category 未提供"}</small>
        </span>
        <span className="overview-category__count">{formatInteger(declaredCount)} 篇</span>
        <span className="overview-category__toggle" aria-hidden="true" />
      </summary>

      {open ? <div className="overview-category__body">
        <form className="overview-category-search" onSubmit={searchCategory} role="search">
          <Search size={15} aria-hidden="true" />
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            aria-label={`在${title}中搜索`}
            placeholder={`在“${title}”中搜索标题、正文或符号`}
          />
          <button type="submit" disabled={!query.trim()}>
            搜索此类别
            <ArrowRight size={14} aria-hidden="true" />
          </button>
        </form>
        <p className="overview-category-search__hint">
          使用统一检索契约并附加 doc_type={categoryKey || "未提供"}，不会只过滤当前 50 条。
        </p>

        {countsDisagree ? (
          <div className="notice danger overview-count-warning" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <div>
              <strong>类别计数不一致</strong>
              <p>总览头部为 {formatInteger(declaredCount)}，类别接口为 {formatInteger(total)}；当前不声明翻页完整。</p>
            </div>
          </div>
        ) : null}

        {pageRemote.loading ? <Skeleton rows={6} /> : null}
        {pageRemote.error ? <ErrorPanel error={pageRemote.error} retry={pageRemote.reload} /> : null}
        {!pageRemote.loading && !pageRemote.error && documents.length === 0 ? (
          <EmptyState
            kind="empty"
            title="这一页没有文档"
            description={total === 0
              ? "类别接口返回 total=0。"
              : "当前 offset 没有返回条目；请回到上一页核对。"}
          />
        ) : null}
        {!pageRemote.loading && !pageRemote.error && documents.length > 0 ? (
          <ul className="overview-document-list" data-testid="overview-document-list">
            {documents.map((document, index) => (
              <DocumentEntry
                key={readString(document, "document_id") ?? `${categoryKey}-${offset + index}`}
                document={document}
                requestedLanguage={language}
              />
            ))}
          </ul>
        ) : null}

        {!pageRemote.loading && !pageRemote.error && total !== undefined ? (
          <div className="overview-pagination">
            <span data-testid="category-page-status">
              第 {formatInteger(start)}–{formatInteger(end)} 篇，共 {formatInteger(total)} 篇
            </span>
            <div>
              <button
                className="button secondary small"
                type="button"
                disabled={!hasPrevious}
                onClick={() => setOffset(Math.max(0, offset - pageLimit))}
              >
                <ChevronLeft size={13} aria-hidden="true" />
                上一页
              </button>
              <button
                className="button secondary small"
                type="button"
                disabled={!hasNext}
                onClick={() => setOffset(offset + pageLimit)}
              >
                下一页
                <ChevronRight size={13} aria-hidden="true" />
              </button>
            </div>
          </div>
        ) : null}
      </div> : null}
    </details>
  );
}

function DocumentEntry({
  document,
  requestedLanguage,
}: {
  document: Record<string, unknown>;
  requestedLanguage: string;
}) {
  const documentId = readString(document, "document_id");
  const title = readNullableString(document, "title");
  const language = readNullableString(document, "language");
  const filePath = readNullableString(document, "file_path");
  const repoPath = readNullableString(document, "repo_path");
  const docType = readNullableString(document, "doc_type");
  const authority = readNullableString(document, "authority_level");
  const lifecycle = readNullableString(document, "lifecycle_state");
  const upstreamStatus = readNullableString(document, "upstream_url_status");
  const translations = readRecords(document, "translations") ?? [];
  const fellBack = language !== null
    && language !== undefined
    && language !== requestedLanguage;
  const displayTitle = title ?? filePath ?? documentId ?? "标题与文档 ID 均未提供";
  const destination = documentId
    ? `/documents/${encodeURIComponent(documentId)}`
    : undefined;

  return (
    <li
      className="overview-document"
      data-testid="overview-document"
      data-document-id={documentId ?? ""}
    >
      <span className="overview-document__icon"><FileText size={16} aria-hidden="true" /></span>
      <div className="overview-document__main">
        <div className="overview-document__heading">
          {destination ? <Link to={destination}>{displayTitle}</Link> : <strong>{displayTitle}</strong>}
          <span className="mono">{documentId ?? "document_id 未提供"}</span>
        </div>
        <div className="tag-row overview-document__tags">
          <span className="tag">{language ?? "语言未提供"}</span>
          <span className="tag">{docType ?? "类型未提供"}</span>
          <span className="tag">等级 {authority ?? "未提供"}</span>
          <StatusBadge kind={lifecycle} label={lifecycle ?? "生命周期未提供"} />
          <span className="tag">来源链接 {upstreamStatus ?? "状态未提供"}</span>
        </div>
        {fellBack ? (
          <div className="overview-language-fallback" data-testid="language-fallback">
            <AlertTriangle size={13} aria-hidden="true" />
            请求 {requestedLanguage}，该组没有对应版本；当前显示真实语言 {language}。
          </div>
        ) : null}
        <p className="overview-document__path mono">
          {repoPath ?? "repo_path 未提供"} / {filePath ?? "file_path 未提供"}
        </p>
        {translations.length > 0 ? (
          <div className="overview-document__translations" aria-label="其他语言版本">
            <span>其他语言版本</span>
            {translations.map((translation, index) => {
              const siblingId = readString(translation, "document_id");
              const siblingLanguage = readNullableString(translation, "language");
              const siblingTitle = readNullableString(translation, "title");
              const label = `${siblingLanguage ?? "语言未提供"} · ${siblingTitle ?? siblingId ?? "标题未提供"}`;
              return siblingId ? (
                <Link
                  key={siblingId}
                  to={`/documents/${encodeURIComponent(siblingId)}`}
                  data-testid="translation-link"
                >
                  {label}
                </Link>
              ) : <span key={`translation-${index}`}>{label}</span>;
            })}
          </div>
        ) : null}
      </div>
      {destination ? (
        <Link className="overview-document__open" to={destination} aria-label={`打开文档：${displayTitle}`}>
          打开
          <ArrowRight size={14} aria-hidden="true" />
        </Link>
      ) : null}
    </li>
  );
}

function MetricCard({ label, value, foot }: { label: string; value: string; foot: string }) {
  return (
    <div className="metric-card">
      <span className="metric-card-label">{label}</span>
      <strong className="metric-card-value">{value}</strong>
      <span className="metric-card-foot">{foot}</span>
    </div>
  );
}

function overviewMetric(loading: boolean, error: Error | null, value: number | undefined) {
  if (loading) return "读取中";
  if (error) return "读取失败";
  return formatInteger(value);
}

function formatInteger(value: number | undefined) {
  return value === undefined ? "未提供" : INTEGER.format(value);
}
