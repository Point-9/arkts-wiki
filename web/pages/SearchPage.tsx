import { AlertTriangle, ArrowRight, Filter, Link2, RotateCcw, Search as SearchIcon, SlidersHorizontal } from "lucide-react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";

import {
  getCapabilities,
  getDedupClusters,
  resolveUrl,
  search as runSearch,
  type FilterPayload,
  type SearchPayload,
} from "../api/client";
import { isRecord, readBoolean, readNullableString, readNumber, readRecords, readString } from "../api/records";
import type { SearchResponse } from "../api/search.generated";
import { EmptyState } from "../components/EmptyState";
import { NoticeStack } from "../components/NoticeStack";
import { ErrorPanel, Panel, Skeleton } from "../components/Page";
import { SearchResultCard } from "../components/SearchResultCard";
import { TruthField } from "../components/TruthField";

const FILTER_OPTIONS = {
  platform: [["openharmony", "OpenHarmony"], ["harmonyos", "HarmonyOS"], ["arkui_x", "ArkUI-X"]],
  arkts_language_version: [["1.1", "ArkTS 1.1"], ["1.2", "ArkTS 1.2 alpha"]],
  language: [["zh-CN", "简体中文"], ["en", "English"]],
  doc_type: [
    ["tutorial", "入门教程"],
    ["howto", "开发指南"],
    ["reference", "API 参考"],
    ["explanation", "概念说明"],
    ["sample", "示例"],
    ["troubleshooting", "常见问题"],
    ["migration", "迁移"],
    ["release_note", "版本说明"],
    ["candidate", "候选资料"],
    ["ai_draft", "AI 草稿"],
  ],
  authority_level: [["A", "A · 正式规范"], ["B", "B · 官方指南"], ["C", "C · 候选资料"], ["D", "D · 实现证据"], ["E", "E · 社区资料"]],
  lifecycle_state: [["published", "已发布"], ["experimental", "实验性"], ["deprecated", "已废弃"], ["archived", "已归档"]],
} as const;

const emptyFilters = {
  platform: "",
  apiFrom: "",
  apiTo: "",
  arkts_language_version: "",
  language: "",
  doc_type: "",
  authority_level: "",
  lifecycle_state: "",
  sdk_version: "",
  publishedFrom: "",
  includeUnknown: false,
};

type SearchLimit = 5 | 10 | 20;
type SearchFilters = typeof emptyFilters;

type SearchPageSnapshot = {
  query: string;
  limit: SearchLimit;
  filters: SearchFilters;
  capabilities: Record<string, unknown> | null;
  capabilityError: Error | null;
  response: SearchResponse | null;
  resolution: Record<string, unknown> | null;
  clusters: Map<string, Record<string, unknown>>;
  error: Error | null;
  scrollY: number;
};

const SEARCH_HISTORY_LIMIT = 20;
const searchPageHistory = new Map<string, SearchPageSnapshot>();

export function SearchPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const restoredSnapshot = useRef(readSearchPageSnapshot(location.key)).current;
  const [query, setQuery] = useState(restoredSnapshot?.query ?? params.get("q") ?? "");
  const [limit, setLimit] = useState<SearchLimit>(restoredSnapshot?.limit ?? 10);
  const [filters, setFilters] = useState<SearchFilters>(restoredSnapshot?.filters ?? {
      ...emptyFilters,
      doc_type: params.get("doc_type") || "",
    });
  const autoRunRef = useRef<string | null>(null);
  const [capabilities, setCapabilities] = useState<Record<string, unknown> | null>(restoredSnapshot?.capabilities ?? null);
  const [capabilityError, setCapabilityError] = useState<Error | null>(restoredSnapshot?.capabilityError ?? null);
  const [response, setResponse] = useState<SearchResponse | null>(restoredSnapshot?.response ?? null);
  const [resolution, setResolution] = useState<Record<string, unknown> | null>(restoredSnapshot?.resolution ?? null);
  const [clusters, setClusters] = useState<Map<string, Record<string, unknown>>>(restoredSnapshot?.clusters ?? new Map());
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Error | null>(restoredSnapshot?.error ?? null);
  const latestSnapshotRef = useRef<SearchPageSnapshot | null>(null);
  const pendingScrollYRef = useRef<number | null>(restoredSnapshot?.scrollY ?? null);
  const activeHistoryKeyRef = useRef(location.key);
  const lockedHistoryKeyRef = useRef<string | null>(null);
  const uncachedHistoryKeyRef = useRef<string | null>(null);
  const pendingSearchParamsRef = useRef<string | null>(null);

  const renderedSnapshot: SearchPageSnapshot = {
    query,
    limit,
    filters,
    capabilities,
    capabilityError,
    response,
    resolution,
    clusters,
    error,
    scrollY: pendingScrollYRef.current ?? 0,
  };
  if (activeHistoryKeyRef.current === location.key && lockedHistoryKeyRef.current !== location.key) {
    latestSnapshotRef.current = renderedSnapshot;
  }

  useLayoutEffect(() => {
    const historyKey = location.key;
    const historyChanged = activeHistoryKeyRef.current !== historyKey;
    const targetSnapshot = historyChanged ? readSearchPageSnapshot(historyKey) : null;
    let firstFrame = 0;
    let secondFrame = 0;

    if (targetSnapshot) {
      const targetParams = new URLSearchParams(location.search);
      const targetFilters = {
        ...targetSnapshot.filters,
        doc_type: targetParams.get("doc_type") || "",
      };
      const targetQuery = targetParams.get("q") ?? targetSnapshot.query;
      const hydratedSnapshot = {
        ...targetSnapshot,
        query: targetQuery,
        filters: targetFilters,
      };
      setQuery(targetQuery);
      setLimit(targetSnapshot.limit);
      setFilters(targetFilters);
      setCapabilities(targetSnapshot.capabilities);
      setCapabilityError(targetSnapshot.capabilityError);
      setResponse(targetSnapshot.response);
      setResolution(targetSnapshot.resolution);
      setClusters(targetSnapshot.clusters);
      setError(targetSnapshot.error);
      setLoading(false);
      pendingScrollYRef.current = targetSnapshot.scrollY;
      latestSnapshotRef.current = hydratedSnapshot;
    } else if (historyChanged) {
      const currentParams = location.search.replace(/^\?/, "");
      if (pendingSearchParamsRef.current === currentParams) {
        latestSnapshotRef.current = renderedSnapshot;
      } else {
        const targetParams = new URLSearchParams(location.search);
        const expiredSnapshot: SearchPageSnapshot = {
          query: targetParams.get("q") || "",
          limit: 10,
          filters: {
            ...emptyFilters,
            doc_type: targetParams.get("doc_type") || "",
          },
          capabilities: renderedSnapshot.capabilities,
          capabilityError: renderedSnapshot.capabilityError,
          response: null,
          resolution: null,
          clusters: new Map(),
          error: null,
          scrollY: 0,
        };
        setQuery(expiredSnapshot.query);
        setLimit(expiredSnapshot.limit);
        setFilters(expiredSnapshot.filters);
        setResponse(null);
        setResolution(null);
        setClusters(new Map());
        setError(null);
        setLoading(false);
        pendingScrollYRef.current = 0;
        latestSnapshotRef.current = expiredSnapshot;
        uncachedHistoryKeyRef.current = historyKey;
      }
    }
    pendingSearchParamsRef.current = null;
    activeHistoryKeyRef.current = historyKey;

    const targetScrollY = pendingScrollYRef.current;

    if (targetScrollY !== null) {
      firstFrame = window.requestAnimationFrame(() => {
        secondFrame = window.requestAnimationFrame(() => {
          restoreWindowScroll(targetScrollY);
          pendingScrollYRef.current = null;
        });
      });
    }

    return () => {
      window.cancelAnimationFrame(firstFrame);
      window.cancelAnimationFrame(secondFrame);
      const snapshot = latestSnapshotRef.current;
      if (uncachedHistoryKeyRef.current === historyKey) {
        uncachedHistoryKeyRef.current = null;
      } else if (lockedHistoryKeyRef.current === historyKey) {
        lockedHistoryKeyRef.current = null;
      } else if (snapshot) {
        writeSearchPageSnapshot(historyKey, { ...snapshot, scrollY: window.scrollY });
      }
    };
    // renderedSnapshot is deliberately captured for a newly pushed history
    // entry; subsequent state changes update latestSnapshotRef directly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.key]);

  useEffect(() => {
    const controller = new AbortController();
    getCapabilities().then(setCapabilities, (reason: unknown) => {
      if (!controller.signal.aborted) setCapabilityError(asError(reason));
    });
    return () => controller.abort();
  }, []);

  const capabilityMap = useMemo(() => {
    const map = new Map<string, Record<string, unknown>>();
    for (const item of capabilities ? readRecords(capabilities, "filters") || [] : []) {
      const field = readString(item, "field");
      if (field) map.set(field, item);
    }
    return map;
  }, [capabilities]);

  const submit = async (event?: FormEvent) => {
    event?.preventDefault();
    const text = query.trim();
    if (!text) return;
    const currentSnapshot = latestSnapshotRef.current;
    if (currentSnapshot && uncachedHistoryKeyRef.current !== location.key) {
      writeSearchPageSnapshot(location.key, { ...currentSnapshot, scrollY: window.scrollY });
      lockedHistoryKeyRef.current = location.key;
    }
    setLoading(true);
    setError(null);
    setResponse(null);
    setResolution(null);
    const nextParams = new URLSearchParams({ q: text });
    if (filters.doc_type) nextParams.set("doc_type", filters.doc_type);
    pendingSearchParamsRef.current = nextParams.toString();
    setParams(nextParams);
    try {
      if (isHttpUrl(text)) {
        const resolved = await resolveUrl({ url: text });
        setResolution(resolved);
        const status = readString(resolved, "status");
        const document = resolved.document;
        if (status === "resolved" && isRecord(document)) {
          const documentId = readString(document, "document_id");
          if (documentId) navigate(`/documents/${encodeURIComponent(documentId)}`);
        }
      } else {
        const payload: SearchPayload = {
          query: text,
          limit,
          caller: "document_search",
          filters: buildFilters(filters, capabilityMap),
        };
        const raw = await runSearch(payload);
        const parsed = parseSearchResponse(raw);
        setResponse(parsed);
        void loadClusters(parsed, setClusters);
      }
    } catch (reason) {
      setError(asError(reason));
    } finally {
      setLoading(false);
    }
  };

  const autoRunKey = params.get("run") === "1" && query.trim()
    ? `${query.trim()}\u0000${filters.doc_type}`
    : null;
  useEffect(() => {
    if (!autoRunKey || autoRunRef.current === autoRunKey) return;
    autoRunRef.current = autoRunKey;
    void submit();
    // The run=1 URL is an explicit one-shot command. submit() removes it
    // before issuing the request, so it cannot loop on subsequent renders.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRunKey]);

  const hasSelectedFilters = Object.entries(filters).some(([key, value]) => key !== "includeUnknown" && Boolean(value));

  return (
    <div className="search-page">
      <section className="search-hero">
        <p className="eyebrow">Unified retrieval · search-contract 2.1</p>
        <h1>从固定证据中，找到可信答案。</h1>
        <p>检索 ArkTS / ArkUI 文档、声明与规范。每条结果都保留版本、来源与精确定位。</p>
        <form className="search-box" onSubmit={submit} role="search">
          <SearchIcon size={21} aria-hidden="true" />
          <input
            aria-label="搜索文档或粘贴来源 URL"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索 API、错误码、日志……或粘贴原文档 URL"
            autoFocus
          />
          <span className="search-hint">URL 将精确解析，不做近似匹配</span>
          <button type="submit" disabled={loading || !query.trim()}>
            {loading ? "检索中" : "搜索"}<ArrowRight size={16} />
          </button>
        </form>
        <div className="search-meta">
          <div className="limit-control">
            <span>返回量</span>
            {[5, 10, 20].map((value) => (
              <button key={value} type="button" className={limit === value ? "active" : ""} onClick={() => setLimit(value as 5 | 10 | 20)}>{value}</button>
            ))}
          </div>
          <span><Link2 size={12} /> 支持固定 commit URL 与锚点</span>
          {capabilities ? <span className="capability-version">{readString(capabilities, "contract_version") || "能力版本未知"}</span> : null}
        </div>
      </section>

      <details className="filter-drawer" open={hasSelectedFilters}>
        <summary><SlidersHorizontal size={15} />过滤与适用范围 <span>{hasSelectedFilters ? "已应用条件" : "7 个核心维度"}</span></summary>
        <div className="filters-grid">
          <SelectFilter label="目标平台" field="platform" value={filters.platform} onChange={(value) => setFilters({ ...filters, platform: value })} />
          <div className="field api-range-field">
            <label>API Level</label>
            <div><input className="input" inputMode="numeric" placeholder="最低" value={filters.apiFrom} onChange={(event) => setFilters({ ...filters, apiFrom: event.target.value })} /><span>—</span><input className="input" inputMode="numeric" placeholder="最高" value={filters.apiTo} onChange={(event) => setFilters({ ...filters, apiTo: event.target.value })} /></div>
          </div>
          <SelectFilter label="ArkTS 语言版本" field="arkts_language_version" value={filters.arkts_language_version} onChange={(value) => setFilters({ ...filters, arkts_language_version: value })} />
          <SelectFilter label="语言" field="language" value={filters.language} onChange={(value) => setFilters({ ...filters, language: value })} />
          <SelectFilter label="文档类型" field="doc_type" value={filters.doc_type} onChange={(value) => setFilters({ ...filters, doc_type: value })} />
          <SelectFilter label="来源等级" field="authority_level" value={filters.authority_level} onChange={(value) => setFilters({ ...filters, authority_level: value })} />
          <SelectFilter label="生命周期" field="lifecycle_state" value={filters.lifecycle_state} onChange={(value) => setFilters({ ...filters, lifecycle_state: value })} />
          <ConditionalFilter label="SDK 版本" field="sdk_version" value={filters.sdk_version} capability={capabilityMap.get("sdk_version")} onChange={(value) => setFilters({ ...filters, sdk_version: value })} />
          <ConditionalFilter label="发布时间" field="published_at" value={filters.publishedFrom} capability={capabilityMap.get("published_at")} onChange={(value) => setFilters({ ...filters, publishedFrom: value })} type="date" />
        </div>
        <div className="filter-footer">
          <label className="checkbox"><input type="checkbox" checked={filters.includeUnknown} onChange={(event) => setFilters({ ...filters, includeUnknown: event.target.checked })} />显式包含版本未知或解析失败的结果</label>
          <button className="button ghost small" type="button" onClick={() => setFilters(emptyFilters)}><RotateCcw size={13} />重置过滤器</button>
        </div>
        {filters.includeUnknown ? <div className="unknown-warning"><AlertTriangle size={13} />严格版本过滤通常排除未知值；你已选择包含，结果中的“未知/解析失败”将保留明确标记。</div> : null}
        {capabilityError ? <div className="unknown-warning"><AlertTriangle size={13} />能力声明读取失败；条件过滤器保持禁用，避免静默忽略条件。</div> : null}
      </details>

      {loading ? <Panel className="search-loading"><Skeleton rows={6} /></Panel> : null}
      {error ? <ErrorPanel error={error} retry={() => void submit()} /> : null}
      {resolution ? <ResolutionResult resolution={resolution} /> : null}
      {response ? <SearchResults response={response} clusters={clusters} /> : null}
      {!loading && !error && !resolution && !response ? <SearchWelcome onExample={(value) => setQuery(value)} /> : null}
    </div>
  );
}

function SearchResults({ response, clusters }: { response: SearchResponse; clusters: Map<string, Record<string, unknown>> }) {
  return (
    <div className="search-results-shell">
      <div className="results-toolbar">
        <div>
          <strong>{response.returned} 条主结果</strong>
          <span>从 {candidateText(response)} 个合格候选中返回 · 不在前端重排</span>
        </div>
        <div className="result-summary-facts">
          <TruthField label="是否还有更多" value={response.has_more} variant="has-more" testId="has-more" />
          <TruthField label="知识快照" value={response.knowledge_snapshot_id} />
          <TruthField label="索引发布" value={response.index_release_id} />
        </div>
      </div>

      <NoticeStack gapNotices={response.gap_notices} degradationNotices={response.degradation_notices} />
      {response.service_truncated ? (
        <div className="notice danger" role="alert" data-testid="service-truncated">
          <AlertTriangle size={16} /><div><strong>本次结果不完整</strong><p>服务截断原因：{response.service_truncation_reason || "原因未提供"}。更多状态不会被伪装成“没有更多”。</p></div>
        </div>
      ) : null}

      <section className="primary-results" data-testid="primary-results" aria-label="主搜索结果">
        {response.results.length ? response.results.map((hit) => (
          <SearchResultCard key={hit.chunk_id || hit.symbol_id || hit.snapshot_url} hit={hit} cluster={hit.dedup_cluster_id ? clusters.get(hit.dedup_cluster_id) : undefined} />
        )) : <Panel><EmptyState kind="no-results" /></Panel>}
      </section>

      {response.exploratory.length ? (
        <section className="exploratory-results" data-testid="exploratory-results" aria-label="探索性低相关结果">
          <header><div><p className="eyebrow">Exploratory · below threshold</p><h2>探索性低相关内容</h2></div><span><AlertTriangle size={14} />这些内容低于主结果阈值，不用于凑数，也不计入“更多”状态。</span></header>
          <div>
            {response.exploratory.map((hit) => <SearchResultCard key={`explore-${hit.chunk_id || hit.symbol_id || hit.snapshot_url}`} hit={hit} exploratory cluster={hit.dedup_cluster_id ? clusters.get(hit.dedup_cluster_id) : undefined} />)}
          </div>
        </section>
      ) : null}
    </div>
  );
}

function ResolutionResult({ resolution }: { resolution: Record<string, unknown> }) {
  const status = readString(resolution, "status") || "unknown";
  const message = readString(resolution, "message") || "服务未提供解析说明。";
  const normalized = readNullableString(resolution, "normalized_url");
  return (
    <Panel className="resolution-panel">
      <div className="resolution-icon"><Link2 size={20} /></div>
      <div>
        <p className="eyebrow">URL resolution · {status}</p>
        <h2>{status === "resolved" ? "已定位到 Wiki 文档" : "该链接尚未收录"}</h2>
        <p>{message}</p>
        {normalized ? <span className="mono">规范化地址：{normalized}</span> : null}
      </div>
    </Panel>
  );
}

function SearchWelcome({ onExample }: { onExample: (value: string) => void }) {
  const examples = ["@Builder 装饰器参数规则", "ForEach keyGenerator 重复键", "ArkTS 1.2 union 类型限制", "BusinessError 401" ];
  return (
    <div className="search-welcome">
      <div className="welcome-copy"><Filter size={18} /><div><strong>从一个精确问题开始</strong><p>版本、错误日志与代码符号能显著提升定位质量。低相关内容不会混入主列表。</p></div></div>
      <div className="example-grid">{examples.map((example) => <button type="button" key={example} onClick={() => onExample(example)}>{example}<ArrowRight size={13} /></button>)}</div>
    </div>
  );
}

function SelectFilter({ label, field, value, onChange }: { label: string; field: keyof typeof FILTER_OPTIONS; value: string; onChange: (value: string) => void }) {
  return <div className="field"><label>{label}</label><select className="select" value={value} onChange={(event) => onChange(event.target.value)}><option value="">全部</option>{FILTER_OPTIONS[field].map(([option, text]) => <option key={option} value={option}>{text}</option>)}</select></div>;
}

function ConditionalFilter({ label, field, value, capability, onChange, type = "text" }: { label: string; field: string; value: string; capability?: Record<string, unknown>; onChange: (value: string) => void; type?: string }) {
  const enabled = readBoolean(capability || {}, "enabled") === true;
  const coverage = readNumber(capability || {}, "measured_coverage");
  return <div className="field conditional-field"><label>{label}<span>{enabled ? "可用" : "当前发布未启用"}</span></label><input className="input" type={type} value={value} disabled={!enabled} onChange={(event) => onChange(event.target.value)} placeholder={enabled ? `输入${label}` : "能力矩阵：enabled=false"} /><small>覆盖率：{coverage === undefined ? "未知 / 分母为 0" : `${Math.round(coverage * 100)}%`} · {field}</small></div>;
}

function buildFilters(values: typeof emptyFilters, capabilities: Map<string, Record<string, unknown>>): FilterPayload[] {
  const items: FilterPayload[] = [];
  const addIn = (field: keyof Pick<typeof values, "platform" | "arkts_language_version" | "language" | "doc_type" | "authority_level" | "lifecycle_state">) => {
    if (values[field]) items.push({ field, operator: field === "platform" ? "any_of" : "in", values: [values[field]], include_unknown: values.includeUnknown });
  };
  addIn("platform"); addIn("arkts_language_version"); addIn("language"); addIn("doc_type"); addIn("authority_level"); addIn("lifecycle_state");
  if (values.apiFrom || values.apiTo) items.push({ field: "api_level", operator: "range", lower: values.apiFrom ? Number(values.apiFrom) : null, upper: values.apiTo ? Number(values.apiTo) : null, include_unknown: values.includeUnknown });
  if (values.sdk_version && readBoolean(capabilities.get("sdk_version") || {}, "enabled")) items.push({ field: "sdk_version", operator: "in", values: [values.sdk_version], include_unknown: values.includeUnknown });
  if (values.publishedFrom && readBoolean(capabilities.get("published_at") || {}, "enabled")) items.push({ field: "published_at", operator: "range", lower: values.publishedFrom, include_unknown: values.includeUnknown });
  return items;
}

function parseSearchResponse(value: Record<string, unknown>): SearchResponse {
  if (value.contract_version !== "search-contract-2.1.0" || !Array.isArray(value.results) || !Array.isArray(value.exploratory) || !Array.isArray(value.gap_notices) || !Array.isArray(value.degradation_notices)) {
    throw new TypeError("检索响应不符合 search-contract-2.1.0；未展示可能失真的结果。 ");
  }
  return value as unknown as SearchResponse;
}

async function loadClusters(response: SearchResponse, setter: (value: Map<string, Record<string, unknown>>) => void) {
  if (![...response.results, ...response.exploratory].some((item) => item.dedup_cluster_id)) return;
  try {
    const raw = await getDedupClusters();
    const map = new Map<string, Record<string, unknown>>();
    for (const cluster of readRecords(raw, "clusters") || []) {
      const id = readString(cluster, "cluster_id");
      if (id) map.set(id, cluster);
    }
    setter(map);
  } catch {
    setter(new Map());
  }
}

function candidateText(response: SearchResponse) {
  if (response.total_candidates_relation === "unknown" || response.total_candidates === null) return "未知";
  return response.total_candidates_relation === "gte" ? `至少 ${response.total_candidates}` : String(response.total_candidates);
}

function isHttpUrl(value: string) { return /^https?:\/\//i.test(value); }
function asError(value: unknown) { return value instanceof Error ? value : new Error(String(value)); }

function readSearchPageSnapshot(key: string) {
  const snapshot = searchPageHistory.get(key);
  if (!snapshot) return null;
  return {
    ...snapshot,
    filters: { ...snapshot.filters },
    clusters: new Map(snapshot.clusters),
  };
}

function writeSearchPageSnapshot(key: string, snapshot: SearchPageSnapshot) {
  searchPageHistory.delete(key);
  searchPageHistory.set(key, {
    ...snapshot,
    filters: { ...snapshot.filters },
    clusters: new Map(snapshot.clusters),
  });
  while (searchPageHistory.size > SEARCH_HISTORY_LIMIT) {
    const oldestKey = searchPageHistory.keys().next().value as string | undefined;
    if (!oldestKey) break;
    searchPageHistory.delete(oldestKey);
  }
}

function restoreWindowScroll(top: number) {
  const previousBehavior = document.documentElement.style.scrollBehavior;
  document.documentElement.style.scrollBehavior = "auto";
  window.scrollTo({ top, left: 0, behavior: "auto" });
  document.documentElement.style.scrollBehavior = previousBehavior;
}
