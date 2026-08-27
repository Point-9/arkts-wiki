import { useEffect, useMemo, type ReactNode } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";

import {
  ApiRequestError,
  getDocument,
  resolveDocumentLinks,
  type DocumentLinksResponse,
} from "../api/client";
import {
  readArray,
  readBoolean,
  readNullableString,
  readNumber,
  readRecord,
  readRecords,
  readString,
} from "../api/records";
import { EmptyState } from "../components/EmptyState";
import {
  collectDocumentLinkHrefs,
  MarkdownContent,
  type MarkdownLinkResolution,
  type MarkdownLinkResolutionMap,
} from "../components/MarkdownContent";
import { NoticeStack } from "../components/NoticeStack";
import { PageHeader, Panel, Skeleton } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";
import { useRemote } from "../hooks/useRemote";

const DEMO_DOCUMENT: Record<string, unknown> = {};

export function DocumentPage() {
  const { documentId } = useParams<{ documentId: string }>();
  const { hash } = useLocation();
  const [searchParams] = useSearchParams();
  const requestedRevision = searchParams.get("revision");
  const isDemo = !documentId || documentId === "demo";
  const { data, error, loading, reload } = useRemote(
    async () => (isDemo ? DEMO_DOCUMENT : getDocument(documentId)),
    [documentId, isDemo],
  );
  useEffect(() => {
    if (!data || !hash) return;
    const anchor = decodeHash(hash);
    const scrollToAnchor = () => document.getElementById(anchor)?.scrollIntoView({ block: "start" });
    const renderFrame = requestAnimationFrame(scrollToAnchor);
    const settleTimer = window.setTimeout(scrollToAnchor, 80);
    return () => {
      cancelAnimationFrame(renderFrame);
      window.clearTimeout(settleTimer);
    };
  }, [data, hash]);

  if (isDemo) {
    return (
      <div data-testid="document-page">
        <PageHeader
          eyebrow="可追溯阅读"
          title="文档阅读"
          description="请从搜索结果打开一篇已收录文档；阅读页不会猜测或拼接其他来源。"
        />
        <EmptyState
          kind="empty"
          title="尚未选择文档"
          description="搜索结果会携带稳定 document_id，并在这里展示正文、版本与来源事实。"
          action={<Link className="button primary" to="/">前往文档搜索</Link>}
        />
      </div>
    );
  }

  if (loading) {
    return (
      <div data-testid="document-page" aria-busy="true">
        <PageHeader eyebrow="可追溯阅读" title="正在读取文档" description={documentId} />
        <Panel><Skeleton rows={8} /></Panel>
      </div>
    );
  }

  if (error) {
    const kind = errorKind(error);
    return (
      <div data-testid="document-page">
        <PageHeader eyebrow="可追溯阅读" title="文档读取失败" description={documentId} />
        <EmptyState
          kind={kind}
          title={kind === "not-found" ? "未找到该文档" : undefined}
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
      <div data-testid="document-page">
        <PageHeader eyebrow="可追溯阅读" title="文档阅读" description={documentId} />
        <EmptyState kind="unavailable" />
      </div>
    );
  }

  return (
    <DocumentRecordView
      document={data}
      requestedId={documentId}
      requestedRevision={requestedRevision}
    />
  );
}

function DocumentRecordView({
  document,
  requestedId,
  requestedRevision,
}: {
  document: Record<string, unknown>;
  requestedId: string;
  requestedRevision: string | null;
}) {
  const metadata = readRecord(document, "metadata") ?? {};
  const outline = readRecords(document, "outline") ?? [];
  const body = readRecords(document, "body") ?? [];
  const translations = readRecords(document, "translations") ?? [];
  const revisions = readRecords(document, "revisions") ?? [];
  const related = readRecords(document, "related") ?? [];
  const cluster = readRecord(document, "dedup_cluster");
  const documentId = readString(document, "document_id") ?? requestedId;
  const revisionId = readNullableString(document, "revision_id");
  const title = readNullableString(document, "title")
    ?? readNullableString(metadata, "title")
    ?? "未命名文档";
  const bodyItems = createBodyItems(body);
  const outlineItems = createOutlineItems(outline, bodyItems);
  const markdownSource = useMemo(
    () => body.map((record) => readNullableString(record, "text") ?? "").join("\n\n"),
    [body],
  );
  const documentLinkHrefs = useMemo(
    () => collectDocumentLinkHrefs(markdownSource),
    [markdownSource],
  );
  const documentLinkRequestKey = useMemo(
    () => JSON.stringify(documentLinkHrefs),
    [documentLinkHrefs],
  );
  const {
    data: documentLinkData,
    error: documentLinkError,
  } = useRemote(
    async (signal) => documentLinkHrefs.length > 0
      ? resolveDocumentLinks(documentId, { hrefs: documentLinkHrefs }, signal)
      : { document_id: documentId, links: [] },
    [documentId, documentLinkRequestKey],
  );
  const documentLinks = useMemo(
    () => createMarkdownLinkResolutionMap(documentLinkData, documentId),
    [documentLinkData, documentId],
  );

  return (
    <div className="document-page" data-testid="document-page">
      <PageHeader
        eyebrow="文档阅读"
        title={title}
        description={`document_id · ${documentId}`}
      />

      {requestedRevision && requestedRevision !== revisionId ? (
        <NoticeStack
          notices={[
            `固定链接请求修订 ${requestedRevision}，但当前发布快照返回修订 ${revisionId ?? "未知"}。后端未提供按 revision_id 读取正文的参数，以下内容严格按接口实际响应展示。`,
          ]}
          testId="revision-mismatch-notice"
        />
      ) : null}

      {documentLinkError && documentLinkHrefs.length > 0 ? (
        <NoticeStack
          notices={[`正文链接暂时无法解析；相对链接已安全禁用。${safeErrorMessage(documentLinkError)}`]}
          testId="document-link-resolution-notice"
        />
      ) : null}

      <div className="document-layout">
        <aside className="document-sidebar">
          <Panel title="目录" description={`${outline.length} 个章节`}>
            {outlineItems.length > 0 ? (
              <nav aria-label="文档目录" data-testid="document-outline">
                <ol className="document-outline">
                  {outlineItems.map(({ record, anchor }, index) => {
                    const heading = readNullableString(record, "title")
                      ?? lastText(readTextList(record, "heading_path"))
                      ?? `章节 ${index + 1}`;
                    const level = readNumber(record, "level") ?? 1;
                    const locator = formatOutlineLocator(record);
                    return (
                      <li key={readString(record, "section_id") ?? `${heading}-${index}`} data-level={level}>
                        {anchor ? <a href={`#${anchor}`}>{heading}</a> : <span>{heading}</span>}
                        {locator ? <small>{locator}</small> : null}
                      </li>
                    );
                  })}
                </ol>
              </nav>
            ) : (
              <EmptyState kind="empty" title="目录尚未提供" description="正文仍按已发布切片顺序展示。" />
            )}
          </Panel>

          <Panel title="状态与适用范围">
            <div className="status-row" aria-label="文档状态">
              <DocumentStatusBadges metadata={metadata} />
            </div>
            <div className="truth-grid">
              <TruthField label="适用平台" value={joinText(readTextList(metadata, "platforms"))} />
              <TruthField label="语料口径" value={dialectLabel(readNullableString(metadata, "corpus_dialect"))} />
              <TruthField label="API Level" value={joinText(readTextList(metadata, "api_levels"))} />
              <TruthField label="SDK 版本" value={readNullableString(metadata, "sdk_version")} />
              <TruthField label="ArkTS 版本" value={readNullableString(metadata, "arkts_language_version")} />
              <TruthField label="版本判定" value={readNullableString(metadata, "version_status")} />
              <TruthField label="权威等级" value={readNullableString(metadata, "authority_level")} />
              <TruthField label="语言" value={readNullableString(metadata, "language")} />
              <TruthField label="文档类型" value={readNullableString(metadata, "doc_type")} />
              <TruthField label="来源格式" value={readNullableString(metadata, "source_format")} />
              <TruthField label="许可状态" value={readNullableString(metadata, "license_status")} variant="approval" testId="document-license-status" />
              <TruthField label="审核状态" value={readNullableString(metadata, "review_status")} variant="approval" testId="document-review-status" />
            </div>
          </Panel>
        </aside>

        <main className="document-main">
          <Panel title="正文" description="正文由已发布切片按顺序重组，不使用带检索重叠的文本。">
            {bodyItems.length > 0 ? (
              <div className="document-body" data-testid="document-body">
                {bodyItems.map((item, index) => (
                  <DocumentChunk
                    key={readString(item.record, "chunk_id") ?? item.anchor}
                    record={item.record}
                    anchor={item.anchor}
                    showHeading={item.showHeading}
                    index={index}
                    documentLinks={documentLinks}
                  />
                ))}
              </div>
            ) : (
              <EmptyState kind="empty" title="正文尚未提供" description="当前响应没有可展示的正文切片。" />
            )}
          </Panel>

          <SourceFacts metadata={metadata} revisionId={revisionId} />
          <Translations records={translations} />
          <RelatedRecords records={related} currentDocumentId={documentId} />
          <RevisionHistory records={revisions} documentId={documentId} currentRevisionId={revisionId} />
          <DedupCluster cluster={cluster} currentDocumentId={documentId} />
        </main>
      </div>
    </div>
  );
}

function DocumentChunk({
  record,
  anchor,
  showHeading,
  index,
  documentLinks,
}: {
  record: Record<string, unknown>;
  anchor: string;
  showHeading: boolean;
  index: number;
  documentLinks: MarkdownLinkResolutionMap;
}) {
  const heading = readNullableString(record, "section_title")
    ?? lastText(readTextList(record, "heading_path"));
  const text = readNullableString(record, "text");
  const lineStart = readNumber(record, "line_start");
  const lineEnd = readNumber(record, "line_end");
  const pageStart = readNumber(record, "page_start");
  const pageEnd = readNumber(record, "page_end");
  const printedStart = readNumber(record, "printed_page_start");
  const printedEnd = readNumber(record, "printed_page_end");
  const hasPageLocator = pageStart !== undefined || printedStart !== undefined;

  return (
    <article id={anchor} className="document-chunk" data-testid="document-chunk">
      {showHeading && heading ? <h2>{heading}</h2> : null}
      <div className="chunk-locator" aria-label={`第 ${index + 1} 个正文切片定位`}>
        {lineStart !== undefined ? (
          <TruthField label="原文行" value={formatRange(lineStart, lineEnd, "L")} />
        ) : null}
        {hasPageLocator ? (
          <>
            <TruthField label="PDF 物理页" value={formatRange(pageStart, pageEnd)} />
            <TruthField label="PDF 印刷页码" value={formatRange(printedStart, printedEnd)} />
          </>
        ) : null}
        {lineStart === undefined && !hasPageLocator ? (
          <TruthField label="来源定位" value={null} />
        ) : null}
      </div>
      {text ? <MarkdownContent documentLinks={documentLinks}>{text}</MarkdownContent> : <p className="missing-value">正文尚未提供</p>}
    </article>
  );
}

function createMarkdownLinkResolutionMap(
  response: DocumentLinksResponse | null,
  documentId: string,
): MarkdownLinkResolutionMap {
  const map = new Map<string, MarkdownLinkResolution>();
  if (!response || response.document_id !== documentId) return map;
  for (const record of response.links) {
    map.set(record.source_href, {
      sourceHref: record.source_href,
      status: record.status,
      kind: record.kind,
      resolvedHref: record.resolved_href ?? undefined,
      targetDocumentId: record.target_document_id ?? undefined,
      fragment: record.fragment ?? undefined,
      fallbackHref: record.fallback_href ?? undefined,
      message: record.message || undefined,
    });
  }
  return map;
}

function SourceFacts({
  metadata,
  revisionId,
}: {
  metadata: Record<string, unknown>;
  revisionId: string | null | undefined;
}) {
  const timestamps = readRecord(metadata, "timestamps") ?? {};
  const profiles = readRecord(metadata, "profiles") ?? {};
  const upstreamUrl = readNullableString(metadata, "upstream_url");
  const upstreamStatus = readNullableString(metadata, "upstream_url_status");
  const sourceCommit = readNullableString(metadata, "source_commit");

  return (
    <Panel title="来源与时间" description="不同时间事实分别展示，不合并成含义模糊的“最后更新时间”。">
      <div className="truth-grid source-facts">
        <TruthField label="仓库 / 来源命名空间" value={readNullableString(metadata, "repo_path")} />
        <TruthField label="来源内文件路径" value={readNullableString(metadata, "file_path")} />
        <TruthField label="revision_id" value={revisionId ? <code>{revisionId}</code> : null} />
        <TruthField label="Git commit" value={sourceCommit ? <code>{sourceCommit}</code> : null} />
        <TruthField
          label="上游原文链接"
          value={upstreamUrl ? <SafeAnchor href={upstreamUrl} external>打开上游原文链接</SafeAnchor> : null}
          testId="document-upstream-url"
        />
        <TruthField label="上游链接状态" value={upstreamStatus} variant="upstream-status" testId="document-upstream-status" />
        <TruthField label="上游修改时间" value={timestampValue(timestamps, "upstream_modified_at")} />
        <TruthField label="Git 提交时间" value={timestampValue(timestamps, "source_commit_committed_at")} />
        <TruthField label="抓取时间" value={timestampValue(timestamps, "fetched_at")} />
        <TruthField label="索引时间" value={timestampValue(timestamps, "indexed_at")} />
        <TruthField label="人工编辑时间" value={timestampValue(timestamps, "manual_edited_at", "edited_at")} />
        <TruthField label="最近检查时间" value={timestampValue(timestamps, "last_checked_at")} />
        <TruthField label="切片配置版本" value={readNullableString(profiles, "chunking_profile_version")} />
        <TruthField label="分析器配置版本" value={readNullableString(profiles, "analyzer_profile_version")} />
      </div>
    </Panel>
  );
}

function Translations({ records }: { records: Record<string, unknown>[] }) {
  return (
    <Panel title="翻译版本" description="不同语言版本保持独立正文；没有对照时间时不推断二者已经同步。">
      {records.length > 0 ? (
        <ul className="linked-records" data-testid="document-translations">
          {records.map((record, index) => {
            const id = readString(record, "document_id");
            const title = readNullableString(record, "title") ?? id ?? `翻译版本 ${index + 1}`;
            const snapshot = readNullableString(record, "snapshot_url");
            return (
              <li key={id ?? `${title}-${index}`}>
                <div>
                  <strong>{id ? <Link to={`/documents/${encodeURIComponent(id)}`}>{title}</Link> : title}</strong>
                  <span>{readNullableString(record, "language") ?? "语言尚未提供"}</span>
                </div>
                <StatusBadge kind={readNullableString(record, "lifecycle_state")} />
                {snapshot ? <SafeAnchor href={snapshot}>内部固定链接</SafeAnchor> : <span>固定链接尚未提供</span>}
              </li>
            );
          })}
        </ul>
      ) : <EmptyState kind="empty" title="暂无翻译版本" description="当前文档没有已登记的结构化翻译关系。" />}
    </Panel>
  );
}

function RelatedRecords({
  records,
  currentDocumentId,
}: {
  records: Record<string, unknown>[];
  currentDocumentId: string;
}) {
  return (
    <Panel title="相关资料" description="关系类型、置信度与证据原样展示；推断关系不会伪装成确定事实。">
      {records.length > 0 ? (
        <ul className="linked-records" data-testid="document-related">
          {records.map((record, index) => {
            const relationId = readString(record, "relation_id") ?? `relation-${index}`;
            const kind = readNullableString(record, "kind");
            const target = otherRelationEnd(record, [currentDocumentId]);
            const href = relationHref(kind, target);
            const evidence = readNullableString(record, "evidence");
            const resolution = readNullableString(record, "resolution");
            const confidence = readNumber(record, "confidence");
            return (
              <li key={relationId}>
                <div>
                  <strong>{href && target ? <Link to={href}>{target}</Link> : target ?? "关联目标尚未提供"}</strong>
                  <span>{kind ?? "关系类型尚未提供"}</span>
                  {evidence ? <p>{evidence}</p> : null}
                </div>
                <div className="relation-facts">
                  <TruthField label="置信度" value={formatConfidence(confidence)} />
                  <TruthField label="解析状态" value={resolution} />
                </div>
              </li>
            );
          })}
        </ul>
      ) : <EmptyState kind="empty" title="暂无相关资料" description="当前没有可展示的结构化关系。" />}
    </Panel>
  );
}

function RevisionHistory({
  records,
  documentId,
  currentRevisionId,
}: {
  records: Record<string, unknown>[];
  documentId: string;
  currentRevisionId: string | null | undefined;
}) {
  return (
    <Panel title="修订历史" description="修订不会原地覆盖；旧 revision 继续保留来源追溯。">
      {records.length > 0 ? (
        <ol className="revision-list" data-testid="document-revisions">
          {records.map((record, index) => {
            const revisionId = readString(record, "revision_id");
            const isCurrent = revisionId != null && revisionId === currentRevisionId;
            return (
              <li id={`revision-${domToken(revisionId ?? String(index))}`} key={revisionId ?? index}>
                <div>
                  <strong>{revisionId ?? "revision_id 尚未提供"}</strong>
                  {isCurrent ? <span className="current-marker" data-kind="current-revision">当前修订</span> : null}
                </div>
                <div className="truth-grid">
                  <TruthField label="来源 commit" value={readNullableString(record, "source_commit")} />
                  <TruthField label="观察时间" value={timestampNode(readNullableString(record, "observed_at"))} />
                  <TruthField label="取代修订" value={readNullableString(record, "supersedes")} />
                  <TruthField label="快照编号" value={readNullableString(record, "snapshot_id")} />
                </div>
                {revisionId ? (
                  <SafeAnchor href={`/doc/${encodeURIComponent(documentId)}@${encodeURIComponent(revisionId)}`}>
                    打开内部固定版本链接
                  </SafeAnchor>
                ) : null}
              </li>
            );
          })}
        </ol>
      ) : <EmptyState kind="empty" title="暂无修订记录" description="当前响应没有可展示的历史 revision。" />}
    </Panel>
  );
}

function DedupCluster({
  cluster,
  currentDocumentId,
}: {
  cluster: Record<string, unknown> | undefined;
  currentDocumentId: string;
}) {
  if (!cluster) {
    return (
      <Panel title="镜像与去重簇">
        <EmptyState kind="empty" title="未登记去重簇" description="该文档按独立主键处理，不会与其他空簇合并。" />
      </Panel>
    );
  }

  const members = readRecords(cluster, "members") ?? [];
  return (
    <Panel title="镜像与去重簇" description="簇成员不占用主搜索结果的额外 Top-K 名额。">
      <div className="truth-grid">
        <TruthField label="簇编号" value={readNullableString(cluster, "cluster_id")} />
        <TruthField label="簇类型" value={readNullableString(cluster, "kind")} />
        <TruthField label="主文档" value={readNullableString(cluster, "primary_document_id")} />
        <TruthField label="当前文档为主条目" value={readBooleanish(cluster, "current_is_primary")} />
      </div>
      {members.length > 0 ? (
        <ul className="linked-records" data-testid="document-dedup-members">
          {members.map((member, index) => {
            const memberId = readString(member, "document_id");
            const memberTitle = readNullableString(member, "title") ?? memberId ?? `簇成员 ${index + 1}`;
            const isPrimary = readBooleanish(member, "is_primary");
            const snapshot = readNullableString(member, "snapshot_url");
            return (
              <li key={memberId ?? index} data-current={memberId === currentDocumentId || undefined}>
                <div>
                  <strong>{memberId ? <Link to={`/documents/${encodeURIComponent(memberId)}`}>{memberTitle}</Link> : memberTitle}</strong>
                  <span>{readNullableString(member, "language") ?? "语言尚未提供"}</span>
                </div>
                <span className="cluster-member-marker" data-kind={isPrimary ? "primary" : "member"}>
                  {isPrimary ? "主条目" : "簇成员"}
                </span>
                <TruthField label="相似度" value={formatConfidence(readNumber(member, "similarity"))} />
                {snapshot ? <SafeAnchor href={snapshot}>内部固定链接</SafeAnchor> : null}
              </li>
            );
          })}
        </ul>
      ) : <EmptyState kind="empty" title="簇成员尚未提供" />}
    </Panel>
  );
}

function DocumentStatusBadges({ metadata }: { metadata: Record<string, unknown> }) {
  const lifecycle = readNullableString(metadata, "lifecycle_state");
  const authority = readNullableString(metadata, "authority_level");
  const dialect = readNullableString(metadata, "corpus_dialect");
  const docType = readNullableString(metadata, "doc_type");
  const versionStatus = readNullableString(metadata, "version_status");
  const isCandidate = lifecycle === "candidate"
    || lifecycle === "experimental"
    || authority === "C"
    || versionStatus === "explicit_unparsed";
  const isCommunity = dialect === "community";
  const isAiDraft = authority === "G" || docType === "ai_draft";

  return (
    <>
      {lifecycle ? <StatusBadge kind={lifecycle} /> : <StatusBadge kind={null} />}
      {isCandidate && lifecycle !== "candidate" ? <StatusBadge kind="candidate" /> : null}
      {isCommunity ? <StatusBadge kind="community" /> : null}
      {isAiDraft ? <StatusBadge kind="ai-draft" /> : null}
    </>
  );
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

function createBodyItems(records: Record<string, unknown>[]) {
  const seenHeadings = new Set<string>();
  return records.map((record, index) => {
    const headingKey = pathKey(readTextList(record, "heading_path"));
    const chunkId = readString(record, "chunk_id");
    const anchor = `chunk-${domToken(chunkId ?? String(index + 1))}`;
    const showHeading = headingKey !== "" && !seenHeadings.has(headingKey);
    if (headingKey) seenHeadings.add(headingKey);
    return { record, anchor, headingKey, showHeading };
  });
}

function createOutlineItems(
  outline: Record<string, unknown>[],
  bodyItems: ReturnType<typeof createBodyItems>,
) {
  const anchors = new Map<string, string[]>();
  for (const item of bodyItems) {
    const values = anchors.get(item.headingKey) ?? [];
    values.push(item.anchor);
    anchors.set(item.headingKey, values);
  }
  const cursors = new Map<string, number>();
  return outline.map((record, index) => {
    const key = pathKey(readTextList(record, "heading_path"));
    const candidates = anchors.get(key) ?? [];
    const cursor = cursors.get(key) ?? 0;
    const anchor = candidates[cursor] ?? bodyItems[index]?.anchor;
    cursors.set(key, cursor + 1);
    return { record, anchor };
  });
}

function readTextList(record: Record<string, unknown>, key: string) {
  return (readArray(record, key) ?? []).flatMap((value) => {
    if (typeof value === "string" || typeof value === "number") return [String(value)];
    return [];
  });
}

function readBooleanish(record: Record<string, unknown>, key: string) {
  const booleanValue = readBoolean(record, key);
  if (booleanValue !== undefined) return booleanValue;
  const numericValue = readNumber(record, key);
  return numericValue === undefined ? undefined : numericValue !== 0;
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
  if (normalizedKind.includes("symbol") || normalizedKind.includes("api")) {
    return `/symbols/${encodeURIComponent(target)}`;
  }
  if (["related", "translation", "example", "migration", "specification", "fault"].some((token) => normalizedKind.includes(token))) {
    return `/documents/${encodeURIComponent(target)}`;
  }
  return undefined;
}

function formatOutlineLocator(record: Record<string, unknown>) {
  const lineStart = readNumber(record, "line_start");
  const lineEnd = readNumber(record, "line_end");
  if (lineStart !== undefined) return formatRange(lineStart, lineEnd, "L") ?? undefined;
  const pageStart = readNumber(record, "page_start");
  const pageEnd = readNumber(record, "page_end");
  return pageStart === undefined ? undefined : `物理页 ${formatRange(pageStart, pageEnd)}`;
}

function timestampValue(record: Record<string, unknown>, ...keys: string[]) {
  for (const key of keys) {
    const value = readNullableString(record, key);
    if (value) return timestampNode(value);
  }
  return null;
}

function timestampNode(value: string | null | undefined): ReactNode {
  if (!value) return null;
  const timestamp = Date.parse(value);
  if (Number.isNaN(timestamp)) return value;
  return <time dateTime={value}>{new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" }).format(timestamp)}</time>;
}

function formatRange(start: number | undefined, end: number | undefined, prefix = "") {
  if (start === undefined) return null;
  return `${prefix}${start}${end !== undefined && end !== start ? `–${prefix}${end}` : ""}`;
}

function formatConfidence(value: number | undefined) {
  if (value === undefined) return null;
  return `${Math.round(value * 1000) / 10}%`;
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

function joinText(values: string[]) {
  return values.length > 0 ? values.join(" · ") : null;
}

function lastText(values: string[]) {
  return values.length > 0 ? values[values.length - 1] : undefined;
}

function pathKey(values: string[]) {
  return values.join("\u001f");
}

function domToken(value: string) {
  return value.replace(/[^a-zA-Z0-9_-]/g, "-");
}

function safeHref(value: string) {
  if (/^https?:\/\//i.test(value) || value.startsWith("#")) return value;
  if (value.startsWith("/") && !value.startsWith("//")) return value;
  return undefined;
}

function decodeHash(hash: string) {
  const value = hash.slice(1);
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function errorKind(error: Error): "not-found" | "forbidden" | "unavailable" {
  if (error instanceof ApiRequestError && error.status === 404) return "not-found";
  if (error instanceof ApiRequestError && (error.status === 401 || error.status === 403)) return "forbidden";
  return "unavailable";
}

function safeErrorMessage(error: Error) {
  if (error instanceof ApiRequestError) {
    if (error.status === 404) return "该 document_id 不存在或当前快照中不可见。";
    if (error.status === 401 || error.status === 403) return "当前身份无权读取该文档。";
    return `文档服务返回 HTTP ${error.status}，未展示内部错误细节。`;
  }
  return "文档服务当前不可用，请稍后重试。";
}
