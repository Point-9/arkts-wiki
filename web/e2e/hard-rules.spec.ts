import { expect, test, type Page, type Route } from "@playwright/test";

import type { AIResponse } from "../api/sse";
import type { Hit, SearchResponse } from "../api/search.generated";

const externalBrowser = process.env.PLAYWRIGHT_EXECUTABLE_PATH;
if (externalBrowser) {
  test.use({ launchOptions: { executablePath: externalBrowser } });
}

const BASE_HIT: Hit = {
  result_kind: "chunk",
  document_match_count: 1,
  document_id: "doc-base",
  revision_id: "rev-base",
  chunk_id: "chunk-base",
  symbol_id: null,
  title: "Base fixture",
  section_path: "Fixture > Base",
  snippet: "Fixture snippet",
  highlights: ["Fixture"],
  locator: {
    page: null,
    printed_page: null,
    line_start: 1,
    line_end: 2,
    anchor: "fixture-base",
  },
  source_id: "source-fixture",
  source_kind: "git",
  repo_path: "fixtures/wiki",
  file_path: "fixture.md",
  manual_revision: null,
  symbol_name: null,
  symbol_kind: null,
  signature: null,
  runtime_flavor: null,
  score: 0.99,
  rerank_score: null,
  recall_channels: ["keyword"],
  match_reason: "fixture match",
  authority_level: "A",
  lifecycle_state: "published",
  license_status: null,
  platforms: ["openharmony"],
  api_level_range: "12-18",
  arkts_language_version: "1.1",
  sdk_version: null,
  corpus_dialect: "openharmony",
  version_status: "explicit",
  version_evidence: "fixture metadata",
  arkts_language_version_evidence: null,
  doc_type: "guide",
  language: "zh-CN",
  translation_of: null,
  dedup_cluster_id: null,
  is_primary: true,
  snapshot_url: "/snapshots/doc-base#fixture-base",
  upstream_url: null,
  upstream_url_status: "missing",
  source_commit: "0123456789abcdef",
  source_commit_committed_at: "2026-01-01T00:00:00Z",
  timestamps: {
    upstream_modified_at: null,
    fetched_at: "2026-01-02T00:00:00Z",
    indexed_at: "2026-01-03T00:00:00Z",
    manual_edited_at: null,
    last_checked_at: "2026-01-04T00:00:00Z",
  },
  extraction_mode: null,
  symbol_confidence: null,
};

function hit(
  id: string,
  overrides: Partial<Hit> = {},
): Hit {
  return {
    ...BASE_HIT,
    ...overrides,
    document_id: overrides.document_id ?? `doc-${id}`,
    revision_id: overrides.revision_id ?? `rev-${id}`,
    chunk_id: overrides.chunk_id ?? `chunk-${id}`,
    title: overrides.title ?? `Fixture ${id}`,
    snapshot_url: overrides.snapshot_url ?? `/snapshots/doc-${id}#chunk-${id}`,
    locator: overrides.locator ?? {
      page: null,
      printed_page: null,
      line_start: 1,
      line_end: 2,
      anchor: `fixture-${id}`,
    },
    timestamps: overrides.timestamps ?? { ...BASE_HIT.timestamps },
  };
}

const SEARCH_FIXTURE: SearchResponse = {
  contract_version: "search-contract-2.1.0",
  query_id: "query-hard-rules",
  capabilities_version: "search-capabilities-1.0.0",
  knowledge_snapshot_id: "snapshot-hard-rules",
  index_release_id: "release-hard-rules",
  threshold_version: "threshold-hard-rules",
  requested_limit: 10,
  returned: 5,
  results: [
    hit("outdated", {
      title: "OUTDATED_STATUS_FIXTURE",
      lifecycle_state: "outdated",
      document_match_count: 3,
    }),
    hit("deprecated", {
      title: "DEPRECATED_STATUS_FIXTURE",
      lifecycle_state: "deprecated",
    }),
    hit("candidate", {
      title: "CANDIDATE_STATUS_FIXTURE",
      lifecycle_state: "candidate",
    }),
    hit("community", {
      title: "COMMUNITY_STATUS_FIXTURE",
      lifecycle_state: "published",
      corpus_dialect: "community",
    }),
    hit("ai-draft", {
      title: "AI_DRAFT_STATUS_FIXTURE",
      lifecycle_state: "draft",
      source_kind: "ai_draft",
    }),
  ],
  exploratory: [
    hit("exploratory", {
      title: "EXPLORATORY_ONLY_MARKER",
      snippet: "EXPLORATORY_SNIPPET_MARKER",
      lifecycle_state: "published",
      score: 0.1,
      is_primary: null,
    }),
  ],
  observed_candidates: 6,
  eligible_observed: 5,
  total_candidates: null,
  total_candidates_relation: "unknown",
  has_more: null,
  gap_notices: ["GAP_NOTICE_VISIBLE_MARKER"],
  degradation_notices: [
    {
      code: "search_capability_degraded",
      requested_capability: "vector",
      applied_capability: "keyword",
      impact: "DEGRADATION_NOTICE_VISIBLE_MARKER",
    },
  ],
  service_truncated: false,
  service_truncation_reason: null,
};

const AI_RESPONSE_FIXTURE: AIResponse = {
  contract_version: "ai-response-contract-1.0.0",
  content: "Use the documented API [1].",
  request_id: "ai-hard-rules-request",
  citations: [
    {
      index: 1,
      title: "CITATION_DOCUMENT_MARKER",
      snapshot_url: "/snapshots/doc-cited#usage",
      result_kind: "chunk",
      document_id: "doc-cited",
      revision_id: "rev-cited",
      chunk_id: "chunk-cited",
      section_path: "API > Widget > Usage",
      locator: "#usage",
      applicable_version: "ArkTS 1.1",
      authority_level: "A",
      lifecycle_state: "published",
    },
  ],
  notices: ["AI_NOTICE_VISIBLE_MARKER"],
};

const REVIEW_QUEUE_FIXTURE = {
  documents: [
    {
      manual_document_id: "manual-review",
      document_id: "doc-review",
      revision_id: "rev-review",
      active_revision_id: null,
      title: "REVIEW_QUEUE_ITEM_MARKER",
      repo_path: "manual/internal",
      file_path: "review/fixture.md",
      review_status: "in_review",
      state: "in_review",
      metadata: {
        title: "REVIEW_QUEUE_ITEM_MARKER",
        author: "Fixture author",
        platforms: ["openharmony"],
        api_levels: [12],
        language: "zh-CN",
        doc_type: "guide",
        authorization: "pending",
        edited_at: "2026-01-05T00:00:00Z",
        source_kind: "manual_internal",
        authority_level: "B",
        corpus_dialect: "openharmony",
      },
      uploaded_by: "admin",
      edited_at: "2026-01-05T00:00:00Z",
      retrieval_status: { status: "not_started", job_id: null, release_id: null },
    },
    {
      document_id: "doc-frozen-git",
      title: "FROZEN_GIT_QUEUE_MARKER",
      repo_path: "official/openharmony_gitcode/docs",
      file_path: "zh-cn/application-dev/reference/frozen.md",
      review_status: "unreviewed",
      lifecycle_state: "published",
      authority_level: "A",
      license_status: null,
      upstream_url_status: "missing",
      edited_at: null,
    },
    {
      document_id: "doc-frozen-pdf",
      title: "FROZEN_PDF_QUEUE_MARKER",
      repo_path: "official/arkts_specification/1.2.0-alpha-20250307",
      file_path: "ArkTS-Specification.pdf",
      review_status: "unreviewed",
      lifecycle_state: "experimental",
      authority_level: "A",
      license_status: null,
      upstream_url_status: "missing",
      edited_at: null,
    },
  ],
} satisfies Record<string, unknown>;

const AUTH_SESSION_FIXTURE = {
  principal_id: "admin",
  roles: ["admin", "editor", "reviewer", "release_manager"],
  capabilities: [
    "manual:read", "manual:edit", "manual:submit", "manual:review",
    "manual:publish", "manual:lifecycle", "publication:read",
    "publication:retry", "ai_draft:save",
  ],
  session_id: "session-fixture",
  authenticated_at: "2026-01-05T00:00:00Z",
  expires_at: "2026-01-06T00:00:00Z",
};

const MANUAL_DETAIL_FIXTURE = {
  manual_document_id: "manual-review",
  document_id: "doc-review",
  revision_id: "rev-review",
  active_revision_id: null,
  active_release_id: null,
  state: "in_review",
  searchable: false,
  repo_path: "manual/internal",
  file_path: "review/fixture.md",
  metadata: REVIEW_QUEUE_FIXTURE.documents[0].metadata,
  uploaded_by: "admin",
  edited_at: "2026-01-05T00:00:00Z",
  content: "# REVIEW_QUEUE_ITEM_MARKER\n\nCANDIDATE_BODY_MARKER",
  preview: { title: "REVIEW_QUEUE_ITEM_MARKER", sections: 1, chunks: 1, chars: 64, outline: [], first_chunks: [] },
  history: [],
  retrieval_status: { status: "not_started", job_id: null, release_id: null },
};

const PUBLICATION_JOB_FIXTURE = {
  job_id: "publish-job-fixture",
  idempotency_key: "publish-idempotency-fixture",
  manual_document_id: "manual-review",
  document_id: "doc-review",
  revision_id: "rev-review",
  action: "publish",
  parent_release_id: "release-hard-rules",
  candidate_release_id: null,
  rules_fingerprint: "rules-fixture",
  requested_by: "admin",
  status: "queued",
  stage: "queued",
  attempts: 0,
  max_attempts: 3,
  progress: {},
  retryable: false,
  created_at: "2026-01-05T00:00:00Z",
  updated_at: "2026-01-05T00:00:00Z",
};

const OVERVIEW_FIXTURE = {
  grouping: "doc_type",
  language: "zh-CN",
  // Deliberately differs from alphabetical/schema order so the UI cannot sort it.
  categories: [
    { category: "reference", title: "API 参考", document_count: 51 },
    { category: "tutorial", title: "入门教程", document_count: 1 },
  ],
  document_count: 52,
  record_count: 53,
  collapsed_translations: 1,
} satisfies Record<string, unknown>;

function overviewDocument(
  index: number,
  language: string,
): Record<string, unknown> {
  const padded = String(index).padStart(3, "0");
  const requestedEnglish = language === "en";

  if (index === 0) {
    return {
      document_id: requestedEnglish ? "doc-reference-en" : "doc-reference-zh",
      title: requestedEnglish
        ? "REFERENCE_DOCUMENT_000_EN"
        : "REFERENCE_DOCUMENT_000_ZH",
      language: requestedEnglish ? "en" : "zh-CN",
      translation_key: "reference/column",
      doc_type: "reference",
      lifecycle_state: "published",
      authority_level: "A",
      corpus_dialect: "openharmony",
      version_status: "explicit",
      api_levels: [12],
      chunk_count: 1,
      repo_path: "fixtures/wiki",
      file_path: requestedEnglish ? "en/column.md" : "zh-cn/column.md",
      snapshot_url: requestedEnglish
        ? "/snapshots/doc-reference-en"
        : "/snapshots/doc-reference-zh",
      upstream_url: null,
      upstream_url_status: "missing",
      source_commit_committed_at: "2026-01-01T00:00:00Z",
      indexed_at: "2026-01-02T00:00:00Z",
      translations: [
        {
          document_id: requestedEnglish ? "doc-reference-zh" : "doc-reference-en",
          language: requestedEnglish ? "zh-CN" : "en",
          title: requestedEnglish
            ? "REFERENCE_TRANSLATION_000_ZH"
            : "REFERENCE_TRANSLATION_000_EN",
          lifecycle_state: "published",
        },
      ],
    };
  }

  const actualLanguage = index === 1 ? "en" : requestedEnglish ? "en" : "zh-CN";
  return {
    document_id: index === 1 ? "doc-reference-en-only" : `doc-reference-${padded}`,
    title: index === 1
      ? "REFERENCE_DOCUMENT_001_EN_FALLBACK"
      : `REFERENCE_DOCUMENT_${padded}_${actualLanguage === "en" ? "EN" : "ZH"}`,
    language: actualLanguage,
    translation_key: index === 1 ? "reference/en-only" : null,
    doc_type: "reference",
    lifecycle_state: "published",
    authority_level: "A",
    corpus_dialect: "openharmony",
    version_status: "explicit",
    api_levels: [12],
    chunk_count: 1,
    repo_path: "fixtures/wiki",
    file_path: `${actualLanguage}/${padded}.md`,
    snapshot_url: `/snapshots/doc-reference-${padded}`,
    upstream_url: null,
    upstream_url_status: "missing",
    source_commit_committed_at: "2026-01-01T00:00:00Z",
    indexed_at: "2026-01-02T00:00:00Z",
    translations: [],
  };
}

function overviewCategoryFixture(
  category: string,
  language: string,
  limit: number,
  offset: number,
): Record<string, unknown> {
  const allDocuments = category === "reference"
    ? Array.from({ length: 51 }, (_, index) => overviewDocument(index, language))
    : [{
        ...overviewDocument(50, language),
        document_id: "doc-tutorial",
        title: "TUTORIAL_DOCUMENT_000",
        doc_type: "tutorial",
      }];

  return {
    category,
    title: category === "reference" ? "API 参考" : "入门教程",
    language,
    total: allDocuments.length,
    limit,
    offset,
    documents: allDocuments.slice(offset, offset + limit),
  };
}

type UpstreamStatus = "missing" | "pending_admin" | "not_applicable";

const RELATIVE_LINK_FALLBACK = "https://gitcode.com/fixtures/wiki/blob/0123456789abcdef/guides/missing.md";

function documentFixture(
  documentId = "doc-missing",
  upstreamStatus: UpstreamStatus = "missing",
): Record<string, unknown> {
  const isLinkFixture = documentId === "doc-links";
  return {
    document_id: documentId,
    revision_id: `rev-${documentId}`,
    title: `DOCUMENT_FIXTURE_${upstreamStatus}`,
    metadata: {
      title: `DOCUMENT_FIXTURE_${upstreamStatus}`,
      repo_path: "fixtures/wiki",
      file_path: isLinkFixture ? "guides/source.md" : `${documentId}.md`,
      snapshot_url: `/snapshots/${documentId}`,
      upstream_url: isLinkFixture
        ? "https://gitcode.com/fixtures/wiki/blob/0123456789abcdef/guides/source.md"
        : null,
      upstream_url_status: isLinkFixture ? "resolved" : upstreamStatus,
      source_commit: "0123456789abcdef",
      lifecycle_state: "published",
      authority_level: "A",
      corpus_dialect: "openharmony",
      platforms: ["openharmony"],
      api_levels: ["12"],
      sdk_version: null,
      arkts_language_version: "1.1",
      version_status: "explicit",
      language: "zh-CN",
      doc_type: "guide",
      source_format: "markdown",
      license_status: null,
      review_status: null,
      timestamps: {
        upstream_modified_at: null,
        source_commit_committed_at: "2026-01-01T00:00:00Z",
        fetched_at: "2026-01-02T00:00:00Z",
        indexed_at: "2026-01-03T00:00:00Z",
        manual_edited_at: null,
        last_checked_at: "2026-01-04T00:00:00Z",
      },
      profiles: {
        chunking_profile_version: "chunk-v1",
        analyzer_profile_version: "analyzer-v1",
      },
    },
    outline: [
      {
        section_id: "usage",
        title: "Usage",
        heading_path: ["Usage"],
        level: 1,
        line_start: 1,
        line_end: 2,
      },
    ],
    body: [
      {
        chunk_id: `chunk-${documentId}`,
        section_title: "Usage",
        heading_path: ["Usage"],
        text: documentId === "doc-images"
          ? "![IMAGE_FIXTURE](./figures/fixture.png)"
          : isLinkFixture
            ? [
                "[RESOLVED_RELATIVE_LINK](relative.md)",
                "[MISSING_RELATIVE_LINK](missing.md)",
                "[DANGEROUS_RELATIVE_LINK](javascript:alert(1))",
              ].join("\n\n")
            : "DOCUMENT_BODY_MARKER",
        line_start: 1,
        line_end: 2,
        snapshot_url: `/snapshots/${documentId}#usage`,
      },
    ],
    translations: [],
    revisions: [],
    related: [],
    dedup_cluster: null,
  };
}

function capability(field: string, enabled: boolean) {
  const isConditional = field === "sdk_version" || field === "published_at";
  return {
    field,
    operators: [field === "api_level" || field === "published_at" ? "range" : field === "platform" ? "any_of" : "in"],
    unknown_policy: "exclude_by_default_warn_on_include",
    applicability_rule_version: "fixture-rule-v1",
    covered_count: enabled ? 10 : 0,
    applicable_count: enabled ? 10 : 0,
    measured_coverage: enabled ? 1 : null,
    coverage_threshold: isConditional ? 0.95 : null,
    enabled,
  };
}

const CAPABILITIES_FIXTURE = {
  contract_version: "search-capabilities-1.0.0",
  index_release_id: "release-hard-rules",
  supported_channels: ["keyword", "symbol"],
  max_limit: 20,
  rerank_enabled: true,
  filters: [
    capability("platform", true),
    capability("api_level", true),
    capability("arkts_language_version", true),
    capability("language", true),
    capability("doc_type", true),
    capability("authority_level", true),
    capability("lifecycle_state", true),
    capability("sdk_version", false),
    capability("published_at", false),
  ],
} satisfies Record<string, unknown>;

type MockOptions = {
  authenticated?: boolean;
  reviewForbidden?: boolean;
  onDraftPost?: (body: unknown) => void;
  onBatchPost?: (body: unknown) => void;
  onManualActionPost?: (action: string, body: unknown) => void;
  onReviewPost?: () => void;
  onLifecyclePost?: () => void;
  onOverviewRequest?: (language: string) => void;
  onOverviewCategoryRequest?: (request: {
    category: string;
    language: string;
    limit: number;
    offset: number;
  }) => void;
  onSearchPost?: (body: unknown) => void;
  onResolveLinksPost?: (documentId: string, body: unknown) => void;
};

async function mockApi(page: Page, options: MockOptions = {}) {
  let authenticated = options.authenticated !== false;
  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname } = url;
    const method = request.method();

    if (method === "GET" && pathname === "/v1/auth/session") {
      return !authenticated
        ? fulfillJson(route, { code: "authentication_required", message: "登录后才能执行此操作" }, 401)
        : fulfillJson(route, AUTH_SESSION_FIXTURE);
    }
    if (method === "POST" && pathname === "/v1/auth/login") {
      authenticated = true;
      return fulfillJson(route, AUTH_SESSION_FIXTURE);
    }
    if (method === "POST" && pathname === "/v1/auth/logout") {
      authenticated = false;
      return fulfillJson(route, { principal_id: "admin", logged_out: true });
    }

    if (method === "GET" && pathname === "/v1/capabilities") {
      return fulfillJson(route, CAPABILITIES_FIXTURE);
    }
    if (method === "POST" && pathname === "/v1/search") {
      options.onSearchPost?.(request.postDataJSON());
      return fulfillJson(route, SEARCH_FIXTURE);
    }
    if (method === "POST" && pathname === "/v1/ai/ask") {
      const body = [
        "event: delta",
        `data: ${JSON.stringify({ text: AI_RESPONSE_FIXTURE.content })}`,
        "",
        "event: response",
        `data: ${JSON.stringify(AI_RESPONSE_FIXTURE)}`,
        "",
        "",
      ].join("\n");
      return route.fulfill({
        status: 200,
        headers: {
          "cache-control": "no-store",
          "content-type": "text/event-stream; charset=utf-8",
        },
        body,
      });
    }
    if (method === "POST" && pathname === "/v1/ai/drafts") {
      options.onDraftPost?.(request.postDataJSON());
      if (!authenticated) {
        return fulfillJson(route, { code: "authentication_required", message: "登录后才能保存草稿" }, 401);
      }
      return fulfillJson(route, {
        draft_id: "draft-explicit-save",
        review_status: "unreviewed",
      });
    }

    if (method === "GET" && pathname === "/v1/overview") {
      const language = url.searchParams.get("language") ?? "zh-CN";
      options.onOverviewRequest?.(language);
      return fulfillJson(route, { ...OVERVIEW_FIXTURE, language });
    }

    const overviewCategoryMatch = pathname.match(/^\/v1\/overview\/([^/]+)$/);
    if (method === "GET" && overviewCategoryMatch) {
      const category = decodeURIComponent(overviewCategoryMatch[1]);
      const language = url.searchParams.get("language") ?? "zh-CN";
      const limit = Number(url.searchParams.get("limit") ?? 50);
      const offset = Number(url.searchParams.get("offset") ?? 0);
      options.onOverviewCategoryRequest?.({ category, language, limit, offset });
      return fulfillJson(
        route,
        overviewCategoryFixture(category, language, limit, offset),
      );
    }

    const documentLinksMatch = pathname.match(/^\/v1\/documents\/([^/]+)\/resolve-links$/);
    if (method === "POST" && documentLinksMatch) {
      const documentId = decodeURIComponent(documentLinksMatch[1]);
      const body = request.postDataJSON() as { hrefs?: unknown };
      options.onResolveLinksPost?.(documentId, body);
      const hrefs = Array.isArray(body.hrefs)
        ? body.hrefs.filter((value): value is string => typeof value === "string")
        : [];
      const links = [
        {
          source_href: "relative.md",
          kind: "relative",
          status: "resolved",
          resolved_href: "/documents/doc-relative",
          target_document_id: "doc-relative",
          fragment: null,
          fallback_href: null,
          message: "",
        },
        {
          source_href: "missing.md",
          kind: "relative",
          status: "target_missing",
          resolved_href: null,
          target_document_id: null,
          fragment: null,
          fallback_href: RELATIVE_LINK_FALLBACK,
          message: "TARGET_NOT_INDEXED_FIXTURE",
        },
        {
          source_href: "javascript:alert(1)",
          kind: "invalid",
          status: "invalid",
          resolved_href: null,
          target_document_id: null,
          fragment: null,
          fallback_href: null,
          message: "UNSAFE_LINK_FIXTURE",
        },
      ].filter((link) => hrefs.includes(link.source_href));
      return fulfillJson(route, { document_id: documentId, links });
    }

    const documentMatch = pathname.match(/^\/v1\/documents\/([^/]+)$/);
    if (method === "GET" && documentMatch) {
      const documentId = decodeURIComponent(documentMatch[1]);
      const suffix = documentId.replace(/^doc-/, "");
      const upstreamStatus: UpstreamStatus = suffix === "pending_admin"
        ? "pending_admin"
        : suffix === "not_applicable"
          ? "not_applicable"
          : documentId === "doc-review"
            ? "pending_admin"
            : "missing";
      return fulfillJson(route, documentFixture(documentId, upstreamStatus));
    }

    const symbolMatch = pathname.match(/^\/v1\/symbols\/([^/]+)$/);
    if (method === "GET" && symbolMatch) {
      const symbolId = decodeURIComponent(symbolMatch[1]);
      return fulfillJson(route, {
        symbol_id: symbolId,
        name: "SYMBOL_FIXTURE",
        metadata: {
          name: "SYMBOL_FIXTURE",
          kind: "function",
          signature: "function fixture(): void",
          snapshot_url: `/snapshots/${symbolId}`,
          upstream_url: null,
          upstream_url_status: "not_applicable",
          lifecycle_state: "published",
          authority_level: "A",
          corpus_dialect: "openharmony",
        },
        versions: [],
        related: [],
      });
    }
    if (method === "GET" && pathname === "/v1/symbols") {
      return fulfillJson(route, { name: "SYMBOL_FIXTURE", symbols: [] });
    }
    if (method === "POST" && pathname === "/v1/resolve") {
      return fulfillJson(route, {
        status: "unknown_source",
        document: null,
        normalized_url: null,
        message: "URL_NOT_INDEXED_FIXTURE",
      });
    }

    if (method === "GET" && pathname === "/v1/catalog/sources") {
      return fulfillJson(route, { sources: [] });
    }
    if (method === "GET" && pathname === "/v1/catalog/exclusions") {
      return fulfillJson(route, { exclusions: [] });
    }
    if (method === "GET" && pathname === "/v1/catalog/dedup-clusters") {
      return fulfillJson(route, { clusters: [] });
    }
    if (method === "GET" && pathname === "/v1/catalog/releases") {
      return fulfillJson(route, {
        releases: [],
        profiles: { chunking: [], analyzer: [] },
      });
    }
    if (method === "GET" && pathname === "/v1/catalog/gaps") {
      return fulfillJson(route, { gaps: [] });
    }
    if (method === "GET" && pathname === "/v1/catalog/health") {
      return fulfillJson(route, {
        documents: 8,
        chunks: 1,
        symbols: 1,
        upstream_url_status: { missing: 8 },
        license_status: { null: 8 },
        review_status: { null: 8 },
      });
    }

    if (method === "GET" && pathname === "/v1/admin/review-queue") {
      return fulfillJson(route, REVIEW_QUEUE_FIXTURE);
    }
    if (method === "GET" && pathname === "/v1/admin/publish-jobs/publish-job-fixture") {
      return fulfillJson(route, { ...PUBLICATION_JOB_FIXTURE, status: "active", stage: "active", candidate_release_id: "release-candidate-fixture", activated_at: "2026-01-05T00:02:00Z" });
    }
    if (method === "GET" && pathname === "/v1/admin/publish-jobs") {
      return fulfillJson(route, { jobs: [PUBLICATION_JOB_FIXTURE] });
    }
    if (method === "POST" && pathname === "/v1/admin/publish-jobs/publish-job-fixture/retry") {
      return fulfillJson(route, PUBLICATION_JOB_FIXTURE);
    }
    if (method === "GET" && /^\/v1\/admin\/audit\/[^/]+$/.test(pathname)) {
      return fulfillJson(route, { events: [] });
    }
    if (method === "POST" && /^\/v1\/admin\/documents\/[^/]+\/review$/.test(pathname)) {
      options.onReviewPost?.();
      if (options.reviewForbidden) {
        return fulfillJson(route, { message: "RBAC_FORBIDDEN_FIXTURE" }, 403);
      }
      return fulfillJson(route, {
        document_id: "doc-review",
        review_status: "approved",
      });
    }
    if (method === "POST" && /^\/v1\/admin\/documents\/[^/]+\/lifecycle$/.test(pathname)) {
      options.onLifecyclePost?.();
      return fulfillJson(route, {
        document_id: "doc-review",
        lifecycle_state: "published",
      });
    }

    if (method === "POST" && pathname === "/v1/manual/documents/batch") {
      const body = request.postDataJSON() as Array<Record<string, unknown>>;
      options.onBatchPost?.(body);
      return fulfillJson(route, {
        accepted: body.slice(0, 1).map((item, index) => ({
          manual_document_id: `manual-batch-${index}`,
          document_id: `doc-batch-${index}`,
          revision_id: `rev-batch-${index}`,
          state: "draft",
          repo_path: "manual/internal",
          file_path: item.path,
          metadata: item.metadata,
          preview: { title: `Batch ${index}`, sections: 1, chunks: 1, chars: 24, outline: [], first_chunks: [] },
        })),
        rejected: body.slice(1).map((item) => ({ path: item.path, stage: "metadata", code: "fixture_rejected", message: "BATCH_REJECTED_MARKER" })),
      });
    }
    if (method === "POST" && pathname === "/v1/manual/documents") {
      const body = request.postDataJSON() as Record<string, unknown>;
      return fulfillJson(route, {
        manual_document_id: "manual-fixture",
        document_id: "doc-manual-fixture",
        revision_id: "rev-manual-fixture",
        state: "draft",
        repo_path: "manual/internal",
        file_path: body.path,
        metadata: body.metadata,
        preview: { title: "Manual fixture", sections: 1, chunks: 1, chars: 24, outline: [], first_chunks: [] },
      });
    }
    const manualActionMatch = pathname.match(/^\/v1\/manual\/documents\/([^/]+)\/(submit|reject|publish|withdraw|deprecate|archive|restore)$/);
    if (method === "POST" && manualActionMatch) {
      const action = manualActionMatch[2];
      options.onManualActionPost?.(action, request.postDataJSON());
      if (options.reviewForbidden) {
        return fulfillJson(route, { code: "permission_denied", message: "RBAC_FORBIDDEN_FIXTURE" }, 403);
      }
      if (action === "publish") return fulfillJson(route, PUBLICATION_JOB_FIXTURE, 202);
      return fulfillJson(route, { manual_document_id: decodeURIComponent(manualActionMatch[1]), state: action === "reject" ? "rejected" : "in_review" });
    }
    const manualDetailMatch = pathname.match(/^\/v1\/manual\/documents\/([^/]+)$/);
    if (method === "GET" && manualDetailMatch) {
      const manualId = decodeURIComponent(manualDetailMatch[1]);
      return fulfillJson(route, {
        ...MANUAL_DETAIL_FIXTURE,
        manual_document_id: manualId,
        document_id: manualId === "manual-review" ? "doc-review" : "doc-manual-fixture",
      });
    }

    return fulfillJson(route, { message: `UNMOCKED_API_FIXTURE ${method} ${pathname}` }, 404);
  });
}

async function fulfillJson(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

async function openSearchResults(page: Page) {
  await mockApi(page);
  await page.goto("/");
  await page.locator('form[role="search"] input').fill("hard rules fixture");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByTestId("primary-results")).toBeVisible();
}

async function openAIResponse(page: Page) {
  await page.goto("/ai");
  await page.locator("#ai-question").fill("Explain the fixture");
  await page.locator("button.ai-submit").click();
  await expect(page.getByTestId("citation-1")).toBeVisible();
}

test("1. primary and exploratory results stay in physically separate containers", async ({ page }) => {
  await openSearchResults(page);

  const primary = page.getByTestId("primary-results");
  const exploratory = page.getByTestId("exploratory-results");
  await expect(primary).toBeVisible();
  await expect(exploratory).toBeVisible();
  await expect(primary).not.toContainText("EXPLORATORY_ONLY_MARKER");
  await expect(primary.locator(".exploratory-card")).toHaveCount(0);
  await expect(exploratory).toContainText("EXPLORATORY_ONLY_MARKER");
  await expect(exploratory.locator(".exploratory-card")).toHaveCount(1);
});

test("1a. folded document results show multiple hit locations without a redundant single-hit label", async ({ page }) => {
  await openSearchResults(page);

  await expect(page.getByTestId("document-match-count")).toHaveCount(1);
  await expect(page.getByTestId("document-match-count")).toHaveText("本次命中 3 处");
  await expect(page.locator("body")).not.toContainText("本次命中 1 处");
});

test("1b. returning from a document restores the exact search without another request", async ({ page }) => {
  let searchPosts = 0;
  await mockApi(page, { onSearchPost: () => { searchPosts += 1; } });
  await page.goto("/");
  await page.locator('form[role="search"] input').fill("preserved search fixture");
  await page.locator(".limit-control").getByRole("button", { name: "20" }).click();
  await page.locator(".filter-drawer summary").click();
  const documentTypeFilter = page.locator(".filters-grid .field").filter({ hasText: "文档类型" }).locator("select");
  await documentTypeFilter.selectOption("howto");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByTestId("primary-results")).toBeVisible();
  expect(searchPosts).toBe(1);

  const lastResult = page.locator(".result-card").nth(4);
  await lastResult.scrollIntoViewIfNeeded();
  const scrollBeforeOpen = await page.evaluate(() => window.scrollY);
  expect(scrollBeforeOpen).toBeGreaterThan(100);
  await Promise.all([
    page.waitForURL(/\/documents\/doc-ai-draft$/),
    lastResult.getByRole("link", { name: "AI_DRAFT_STATUS_FIXTURE" }).click(),
  ]);

  await Promise.all([
    page.waitForURL(/\/?q=preserved\+search\+fixture&doc_type=howto$/),
    page.getByRole("button", { name: "返回上一步" }).click(),
  ]);
  await expect(page.locator('form[role="search"] input')).toHaveValue("preserved search fixture");
  await expect(page.locator(".limit-control").getByRole("button", { name: "20" })).toHaveClass(/active/);
  await expect(documentTypeFilter).toHaveValue("howto");
  await expect(page.getByTestId("primary-results")).toContainText("AI_DRAFT_STATUS_FIXTURE");
  expect(searchPosts).toBe(1);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(100);
  await expect.poll(() => lastResult.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return rect.bottom > 64 && rect.top < window.innerHeight;
  })).toBe(true);
});

test("1c. a directly opened document returns safely to the Wiki search home", async ({ page }) => {
  await mockApi(page);
  await page.goto("/documents/doc-base");
  await expect(page.getByRole("button", { name: "返回上一步" })).toBeVisible();
  await page.getByRole("button", { name: "返回上一步" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator('form[role="search"]')).toBeVisible();
});

test("1d. browser history restores each search entry instead of mixing their results", async ({ page }) => {
  let searchPosts = 0;
  await mockApi(page, { onSearchPost: () => { searchPosts += 1; } });
  await page.goto("/");
  const searchInput = page.locator('form[role="search"] input');
  const submitButton = page.locator('form[role="search"] button[type="submit"]');

  await searchInput.fill("first preserved query");
  await submitButton.click();
  await expect(page.getByTestId("primary-results")).toBeVisible();

  await searchInput.fill("second preserved query");
  await submitButton.click();
  await expect(page).toHaveURL(/q=second\+preserved\+query$/);
  expect(searchPosts).toBe(2);

  await page.goBack();
  await expect(page).toHaveURL(/q=first\+preserved\+query$/);
  await expect(searchInput).toHaveValue("first preserved query");
  await expect(page.getByTestId("primary-results")).toBeVisible();
  expect(searchPosts).toBe(2);

  await page.goForward();
  await expect(page).toHaveURL(/q=second\+preserved\+query$/);
  await expect(searchInput).toHaveValue("second preserved query");
  await expect(page.getByTestId("primary-results")).toBeVisible();
  expect(searchPosts).toBe(2);
});

test("1e. an evicted search snapshot never displays results from a different URL", async ({ page }) => {
  test.setTimeout(60_000);
  let searchPosts = 0;
  await mockApi(page, { onSearchPost: () => { searchPosts += 1; } });
  await page.goto("/");
  const searchInput = page.locator('form[role="search"] input');
  const submitButton = page.locator('form[role="search"] button[type="submit"]');

  for (let index = 1; index <= 21; index += 1) {
    await searchInput.fill(`bounded query ${index}`);
    await submitButton.click();
    await expect(page).toHaveURL(new RegExp(`q=bounded\\+query\\+${index}$`));
    await expect(page.getByTestId("primary-results")).toBeVisible();
  }
  expect(searchPosts).toBe(21);

  await page.evaluate(() => window.history.go(-20));
  await expect(page).toHaveURL(/q=bounded\+query\+1$/);
  await expect(searchInput).toHaveValue("bounded query 1");
  await expect(page.getByTestId("primary-results")).toHaveCount(0);
  expect(searchPosts).toBe(21);

  await page.goForward();
  await expect(page).toHaveURL(/q=bounded\+query\+2$/);
  await expect(searchInput).toHaveValue("bounded query 2");
  await expect(page.getByTestId("primary-results")).toBeVisible();
  expect(searchPosts).toBe(21);
});

test("2. gap and degradation notices are both visible", async ({ page }) => {
  await openSearchResults(page);

  await expect(page.getByTestId("gap-notices")).toContainText("GAP_NOTICE_VISIBLE_MARKER");
  await expect(page.getByTestId("degradation-notices")).toContainText("DEGRADATION_NOTICE_VISIBLE_MARKER");
});

test("3. has_more null is rendered as unknown", async ({ page }) => {
  await openSearchResults(page);

  const hasMore = page.getByTestId("has-more");
  await expect(hasMore).toHaveAttribute("data-state", "unknown");
  await expect(hasMore).toContainText("未知");
});

test("4. null upstream URLs retain missing, pending_admin, and not_applicable states", async ({ page }) => {
  await mockApi(page);

  for (const status of ["missing", "pending_admin", "not_applicable"] as const) {
    await page.goto(`/documents/doc-${status}`);
    const upstreamUrl = page.getByTestId("document-upstream-url");
    const upstreamStatus = page.getByTestId("document-upstream-status");
    await expect(upstreamUrl).toHaveAttribute("data-state", "missing");
    await expect(upstreamStatus).toHaveAttribute("data-state", status);
    await expect(upstreamStatus).toContainText(status);
  }
});

test("5. no page calls an external link a permanent link", async ({ page }) => {
  test.setTimeout(60_000);
  await mockApi(page);

  const paths = [
    "/",
    "/documents",
    "/documents/doc-missing",
    "/ai",
    "/symbols/sym-fixture",
    "/manual",
    "/admin/review",
    "/catalog/sources",
    "/catalog/rules",
    "/catalog/health",
  ];

  for (const path of paths) {
    await page.goto(path);
    await expect(page.locator("#main-content")).toBeVisible();
    await expect(page.locator("body")).not.toContainText("永久链接");
  }
});

test("6. five governance states have distinct kind, class, and computed style", async ({ page }) => {
  await openSearchResults(page);

  const kinds = ["outdated", "deprecated", "candidate", "community", "ai-draft"] as const;
  const computedStyles: string[] = [];
  for (const kind of kinds) {
    const badge = page.locator(`[data-testid="status-badge"][data-kind="${kind}"]`).first();
    await expect(badge).toBeVisible();
    await expect(badge).toHaveClass(new RegExp(`(?:^|\\s)status-badge--${kind}(?:\\s|$)`));
    computedStyles.push(await badge.evaluate((element) => {
      const style = getComputedStyle(element);
      return [style.color, style.backgroundColor, style.borderColor].join("|");
    }));
  }

  expect(new Set(computedStyles).size).toBe(kinds.length);
});

test("7. capability-disabled SDK and published filters cannot be edited", async ({ page }) => {
  await mockApi(page);
  await page.goto("/");
  await expect(page.locator(".capability-version")).toContainText("search-capabilities-1.0.0");
  await page.locator("details.filter-drawer > summary").click();

  const sdk = page.locator(".conditional-field").filter({ hasText: "sdk_version" }).locator("input");
  const published = page.locator(".conditional-field").filter({ hasText: "published_at" }).locator("input");
  await expect(sdk).toBeDisabled();
  await expect(published).toBeDisabled();
  await expect(sdk).toHaveAttribute("placeholder", /enabled=false/);
  await expect(published).toHaveAttribute("placeholder", /enabled=false/);
});

test("8. governance controls remain visible and surface a mocked server 403", async ({ page }) => {
  let reviewPosts = 0;
  let lifecyclePosts = 0;
  let manualActionPosts = 0;
  await mockApi(page, {
    reviewForbidden: true,
    onReviewPost: () => { reviewPosts += 1; },
    onLifecyclePost: () => { lifecyclePosts += 1; },
    onManualActionPost: () => { manualActionPosts += 1; },
  });
  await page.goto("/admin/review");
  await page.locator(".queue-item").click();

  const actions = page.locator(".action-grid button");
  await expect(actions).toHaveCount(6);
  for (let index = 0; index < 6; index += 1) {
    await expect(actions.nth(index)).toBeVisible();
  }

  const fields = page.locator(".governance-form input");
  await expect(fields).toHaveCount(1);
  await expect(page.locator(".session-actor")).toContainText("admin");
  await fields.first().fill("RBAC fixture attempt");
  await page.locator(".governance-form textarea").fill("Authorization fixture basis");
  await actions.first().click();

  await expect(page.getByText("RBAC_FORBIDDEN_FIXTURE")).toBeVisible();
  expect(manualActionPosts).toBe(1);
  expect(reviewPosts).toBe(0);
  expect(lifecyclePosts).toBe(0);
});

test("8a. review queue excludes frozen Git and PDF corpus records", async ({ page }) => {
  await mockApi(page);
  await page.goto("/admin/review");

  await expect(page.getByText("REVIEW_QUEUE_ITEM_MARKER")).toBeVisible();
  await expect(page.getByText("FROZEN_GIT_QUEUE_MARKER")).toHaveCount(0);
  await expect(page.getByText("FROZEN_PDF_QUEUE_MARKER")).toHaveCount(0);
  await expect(page.getByText("人工来源内容 · 1")).toBeVisible();
});

test.fixme("8b. real backend rejects an unauthorized governance write with 4xx", async ({ request }) => {
  // Deliberately no Playwright route mock. Enable this in the deployment E2E
  // profile that starts a migrated/auth-configured backend; the default browser
  // suite starts only Vite and must not depend on a developer's live database.
  const response = await request.post("/v1/admin/documents/rbac-probe-not-a-real-document/review", {
    data: {
      status: "approved",
      reviewer: "forged-browser-identity",
      note: "RBAC acceptance probe",
    },
  });
  expect([401, 403]).toContain(response.status());
});

test("8c. manual approval uses one manual action and observes the accepted publication job", async ({ page }) => {
  const actions: Array<{ action: string; body: unknown }> = [];
  let reviewPosts = 0;
  let lifecyclePosts = 0;
  await mockApi(page, {
    onManualActionPost: (action, body) => { actions.push({ action, body }); },
    onReviewPost: () => { reviewPosts += 1; },
    onLifecyclePost: () => { lifecyclePosts += 1; },
  });
  await page.goto("/admin/review");
  await page.locator(".queue-item").click();
  await page.locator(".governance-form input").fill("Approve fixture revision");
  await page.locator(".governance-form textarea").fill("Internal original approved for Wiki retrieval and AI citations");
  await page.getByRole("button", { name: "批准并发布", exact: true }).click();

  await expect.poll(() => actions.length).toBe(1);
  expect(actions[0]).toEqual({
    action: "publish",
    body: {
      note: "Approve fixture revision",
      authorization_decision: "approved",
      authorization_basis: "Internal original approved for Wiki retrieval and AI citations",
    },
  });
  expect(reviewPosts).toBe(0);
  expect(lifecyclePosts).toBe(0);
  await expect(page.getByTestId("publication-job")).toContainText("publish-job-fixture");
  await expect(page.getByTestId("publication-job")).toContainText(/已排队|已发布/);
});

test("8d. batch upload calls the server batch endpoint once and renders every outcome", async ({ page }) => {
  const batches: unknown[] = [];
  await mockApi(page, { onBatchPost: (body) => { batches.push(body); } });
  await page.goto("/manual");
  await page.locator('input[type="file"][multiple]').setInputFiles([
    { name: "accepted.md", mimeType: "text/markdown", buffer: Buffer.from("# Accepted\n\nBody") },
    { name: "rejected.md", mimeType: "text/markdown", buffer: Buffer.from("# Rejected\n\nBody") },
  ]);
  await page.locator(".metadata-form .field").filter({ hasText: "内容作者" }).locator("input").fill("Fixture author");
  await page.locator(".metadata-form .field").filter({ hasText: "API Level" }).locator("input").fill("12");
  await page.getByRole("button", { name: "校验并创建 2 个草稿", exact: true }).click();

  await expect.poll(() => batches.length).toBe(1);
  expect(batches[0]).toBeInstanceOf(Array);
  expect(batches[0]).toHaveLength(2);
  expect((batches[0] as Array<{ metadata: { doc_type: string } }>)[0].metadata.doc_type).toBe("howto");
  await expect(page.locator(".batch-result.accepted").getByText("accepted.md", { exact: true })).toBeVisible();
  await expect(page.getByText("BATCH_REJECTED_MARKER", { exact: false })).toBeVisible();
});

test("9. AI response stays temporary until the explicit draft-save click", async ({ page }) => {
  let draftPosts = 0;
  await mockApi(page, { onDraftPost: () => { draftPosts += 1; } });
  await openAIResponse(page);

  expect(draftPosts).toBe(0);
  const saveButton = page.getByTestId("draft-controls").locator("button");
  await expect(saveButton).toBeEnabled();
  await saveButton.click();
  await expect.poll(() => draftPosts).toBe(1);
  await expect(page.getByTestId("draft-controls")).toContainText("draft-explicit-save");
});

test("9a. anonymous AI questions remain available while draft save redirects to login", async ({ page }) => {
  let draftPosts = 0;
  await mockApi(page, { authenticated: false, onDraftPost: () => { draftPosts += 1; } });
  await openAIResponse(page);

  const saveButton = page.getByTestId("draft-controls").locator("button");
  await expect(saveButton).toContainText("登录后保存");
  await saveButton.click();
  await expect(page).toHaveURL(/\/login\?returnTo=%2Fai$/);
  expect(draftPosts).toBe(0);

  await page.locator("#login-username").fill("admin");
  await page.locator("#login-password").fill("correct horse battery staple");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page).toHaveURL(/\/ai$/);
  await expect(page.getByTestId("ai-report")).toContainText("Use the documented API");
  await expect(page.getByTestId("ai-report")).toContainText(AI_RESPONSE_FIXTURE.request_id);
  await page.getByTestId("draft-controls").getByRole("button", { name: "保存为建议草稿" }).click();
  await expect.poll(() => draftPosts).toBe(1);
});

test("9aa. an AI draft stays bound to the question that produced its response", async ({ page }) => {
  const draftBodies: Record<string, unknown>[] = [];
  await mockApi(page, { onDraftPost: (body) => { draftBodies.push(body as Record<string, unknown>); } });
  await openAIResponse(page);

  await page.locator("#ai-question").fill("A different follow-up question");
  await page.getByTestId("draft-controls").getByRole("button", { name: "保存为建议草稿" }).click();
  await expect.poll(() => draftBodies.length).toBe(1);
  expect(draftBodies[0]?.question).toBe("Explain the fixture");
});

test("9b. protected manual route logs in and returns to the original target", async ({ page }) => {
  await mockApi(page, { authenticated: false });
  await page.goto("/manual");
  await expect(page).toHaveURL(/\/login\?returnTo=%2Fmanual$/);
  await page.locator("#login-username").fill("admin");
  await page.locator("#login-password").fill("correct horse battery staple");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page).toHaveURL(/\/manual$/);
  await expect(page.getByText("人工文档管理", { exact: true })).toBeVisible();
});

test("10. final SSE citations are numbered, clickable, and mapped to document and section", async ({ page }) => {
  await mockApi(page);
  await openAIResponse(page);

  const inlineCitation = page.getByTestId("ai-report").locator('a[href="#citation-1"]');
  await expect(inlineCitation).toBeVisible();
  await expect(inlineCitation).toHaveText("1");
  await inlineCitation.click();
  await expect(page).toHaveURL(/#citation-1$/);

  const citation = page.getByTestId("citation-1");
  await expect(citation.locator('a.citation-number[href="#citation-1"]')).toHaveText("[1]");
  await expect(citation.locator('a[href="/documents/doc-cited"]')).toContainText("CITATION_DOCUMENT_MARKER");
  await expect(citation).toContainText("API > Widget > Usage");
});

test("11. internal fixed links resolve the document, revision, and chunk anchor without inventing history", async ({ page }) => {
  await mockApi(page);
  await page.goto("/doc/doc-base@rev-doc-base#chunk-chunk-doc-base");

  await expect(page).toHaveURL(/\/documents\/doc-base\?revision=rev-doc-base#chunk-chunk-doc-base$/);
  await expect(page.locator("#chunk-chunk-doc-base")).toContainText("DOCUMENT_BODY_MARKER");
  await expect(page.getByRole("link", { name: "打开内部固定链接", exact: true })).toHaveCount(0);
  await expect(page.getByTestId("revision-mismatch-notice")).toHaveCount(0);

  await page.goto("/doc/doc-base@rev-old#chunk-chunk-doc-base");
  await expect(page.getByTestId("revision-mismatch-notice")).toContainText("后端未提供按 revision_id 读取正文的参数");
});

test("12. symbol fixed links resolve to the symbol detail route", async ({ page }) => {
  await mockApi(page);
  await page.goto("/symbol/sym-fixture");

  await expect(page).toHaveURL(/\/symbols\/sym-fixture$/);
  await expect(page.getByRole("link", { name: "组件与规范", exact: true })).toHaveCount(0);
  await expect(page.getByTestId("symbol-page")).toContainText("SYMBOL_FIXTURE");
});

test("13. overview preserves API category order and stops at document leaves", async ({ page }) => {
  const categoryRequests: Array<{ category: string; language: string; limit: number; offset: number }> = [];
  await mockApi(page, {
    onOverviewCategoryRequest: (request) => { categoryRequests.push(request); },
  });
  await page.goto("/documents");

  const overview = page.getByTestId("documents-overview-page");
  await expect(overview).toBeVisible();
  const categories = page.getByTestId("overview-category");
  await expect(categories).toHaveCount(2);
  await expect(categories.nth(0)).toContainText("API 参考");
  await expect(categories.nth(0)).toContainText("51");
  await expect(categories.nth(1)).toContainText("入门教程");
  await expect(page.locator('[data-testid="overview-category"][open]')).toHaveCount(0);
  expect(categoryRequests).toHaveLength(0);

  await openOverviewCategory(page, "API 参考");
  await expect.poll(() => categoryRequests.some((request) => (
    request.category === "reference"
    && request.language === "zh-CN"
    && request.limit === 50
    && request.offset === 0
  ))).toBe(true);

  const documentList = page.getByTestId("overview-document-list");
  await expect(documentList).toBeVisible();
  await expect(documentList.getByTestId("overview-document")).toHaveCount(50);
  await expect(page.locator(".wiki-subcategory, [data-testid='overview-subcategory']")).toHaveCount(0);
  await expect(documentList.locator("[data-testid='overview-document-list']")).toHaveCount(0);
  await expect(documentList.getByTestId("overview-document").locator("details, [aria-expanded]"))
    .toHaveCount(0);
});

test("14. overview pagination covers the declared 51 documents exactly once", async ({ page }) => {
  const categoryRequests: Array<{ category: string; language: string; limit: number; offset: number }> = [];
  await mockApi(page, {
    onOverviewCategoryRequest: (request) => { categoryRequests.push(request); },
  });
  await page.goto("/documents");
  await openOverviewCategory(page, "API 参考");

  const status = page.getByTestId("category-page-status");
  const previous = page.getByRole("button", { name: "上一页", exact: true });
  const next = page.getByRole("button", { name: "下一页", exact: true });
  await expect(status).toContainText("51");
  await expect(previous).toBeDisabled();
  await expect(next).toBeEnabled();

  const firstPage = await visibleOverviewDocumentIndexes(page);
  expect(firstPage).toEqual(Array.from({ length: 50 }, (_, index) => index));

  await next.click();
  await expect(page.getByTestId("overview-document")).toHaveCount(1);
  await expect(previous).toBeEnabled();
  await expect(next).toBeDisabled();
  const secondPage = await visibleOverviewDocumentIndexes(page);
  expect(secondPage).toEqual([50]);

  const walked = [...firstPage, ...secondPage];
  expect(walked).toHaveLength(51);
  expect(new Set(walked).size).toBe(51);
  expect(categoryRequests.some((request) => request.offset === 0 && request.limit === 50)).toBe(true);
  expect(categoryRequests.some((request) => request.offset === 50 && request.limit === 50)).toBe(true);
});

test("15. translations stay inline and language fallback remains truthful", async ({ page }) => {
  const overviewLanguages: string[] = [];
  const categoryRequests: Array<{ category: string; language: string; limit: number; offset: number }> = [];
  await mockApi(page, {
    onOverviewRequest: (language) => { overviewLanguages.push(language); },
    onOverviewCategoryRequest: (request) => { categoryRequests.push(request); },
  });
  await page.goto("/documents");
  await openOverviewCategory(page, "API 参考");

  const chineseRepresentative = page.getByTestId("overview-document")
    .filter({ hasText: "REFERENCE_DOCUMENT_000_ZH" });
  const englishTranslation = chineseRepresentative.locator('a[href="/documents/doc-reference-en"]');
  await expect(englishTranslation).toBeVisible();
  await expect(englishTranslation).toContainText("REFERENCE_TRANSLATION_000_EN");

  const fallbackDocument = page.getByTestId("overview-document")
    .filter({ hasText: "REFERENCE_DOCUMENT_001_EN_FALLBACK" });
  const fallbackNotice = fallbackDocument.getByTestId("language-fallback");
  await expect(fallbackNotice).toBeVisible();
  await expect(fallbackNotice).toContainText("en");
  await expect(fallbackNotice).toContainText("zh-CN");

  await page.getByLabel("目录语言").selectOption("en");
  await expect.poll(() => overviewLanguages.includes("en")).toBe(true);
  await openOverviewCategory(page, "API 参考");
  await expect.poll(() => categoryRequests.some((request) => (
    request.category === "reference" && request.language === "en"
  ))).toBe(true);
  await expect(page.getByTestId("overview-category").nth(0)).toContainText("51");
  await expect(page.getByTestId("overview-category").nth(1)).toContainText("入门教程");

  const englishRepresentative = page.getByTestId("overview-document")
    .filter({ hasText: "REFERENCE_DOCUMENT_000_EN" });
  await expect(englishRepresentative).toBeVisible();
  const chineseTranslation = englishRepresentative.locator('a[href="/documents/doc-reference-zh"]');
  await expect(chineseTranslation).toBeVisible();
  await chineseTranslation.click();
  await expect(page).toHaveURL(/\/documents\/doc-reference-zh$/);
  await expect(page.locator("#chunk-chunk-doc-reference-zh")).toContainText("DOCUMENT_BODY_MARKER");
});

test("16. category search moves to unified search with an exact doc_type filter", async ({ page }) => {
  const searchPosts: unknown[] = [];
  await mockApi(page, {
    onSearchPost: (body) => { searchPosts.push(body); },
  });
  await page.goto("/documents");
  await openOverviewCategory(page, "API 参考");

  const categorySearch = page.locator("form.overview-category-search");
  await categorySearch.locator("input").fill("Column");
  await categorySearch.locator('button[type="submit"]').click();
  await expect(page.locator('form[role="search"]')).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.get("q")).toBe("Column");
  await expect.poll(() => new URL(page.url()).searchParams.get("doc_type")).toBe("reference");

  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect.poll(() => searchPosts.length).toBeGreaterThan(0);
  const payload = searchPosts.at(-1) as {
    query?: unknown;
    caller?: unknown;
    filters?: unknown;
  };
  expect(payload).toMatchObject({ query: "Column", caller: "document_search" });
  expect(payload.filters).toEqual(expect.arrayContaining([
    expect.objectContaining({
      field: "doc_type",
      operator: "in",
      values: ["reference"],
    }),
  ]));
});

test("17. document images are removed from rendered content", async ({ page }) => {
  await mockApi(page);
  await page.goto("/documents/doc-images");

  await expect(page.getByRole("img", { name: "IMAGE_FIXTURE" })).toHaveCount(0);
  await expect(page.getByText("IMAGE_FIXTURE")).toHaveCount(0);
});

test("18. document-relative links resolve internally and degrade without unsafe current-page fallbacks", async ({ page }) => {
  const resolutionRequests: Array<{ documentId: string; body: unknown }> = [];
  await mockApi(page, {
    onResolveLinksPost: (documentId, body) => {
      resolutionRequests.push({ documentId, body });
    },
  });
  await page.goto("/documents/doc-links");

  await expect.poll(() => resolutionRequests.length).toBeGreaterThan(0);
  expect(resolutionRequests.every(({ documentId }) => documentId === "doc-links")).toBe(true);
  const requestedHrefs = resolutionRequests.flatMap(({ body }) => {
    const hrefs = (body as { hrefs?: unknown }).hrefs;
    return Array.isArray(hrefs) ? hrefs : [];
  });
  expect(requestedHrefs).toEqual(expect.arrayContaining([
    "relative.md",
    "missing.md",
    "javascript:alert(1)",
  ]));

  const documentBody = page.getByTestId("document-body");
  const resolved = documentBody.locator("a").filter({ hasText: "RESOLVED_RELATIVE_LINK" });
  await expect(resolved).toHaveCount(1);
  await expect(resolved).toHaveAttribute("href", "/documents/doc-relative");
  await expect(resolved).not.toHaveAttribute("href", "#");

  const missing = documentBody.locator("a").filter({ hasText: "MISSING_RELATIVE_LINK" });
  await expect(missing).toHaveCount(1);
  await expect(missing).toHaveAttribute("href", RELATIVE_LINK_FALLBACK);
  await expect(missing).not.toHaveAttribute("href", "#");
  await expect(missing).toHaveAttribute("target", "_blank");
  const missingExplanation = await missing.evaluate((element) => [
    element.getAttribute("title"),
    element.getAttribute("aria-label"),
    element.parentElement?.textContent,
  ].filter(Boolean).join(" "));
  expect(missingExplanation).toMatch(/TARGET_NOT_INDEXED_FIXTURE|未收录/);

  await expect(documentBody.getByText("DANGEROUS_RELATIVE_LINK", { exact: true })).toBeVisible();
  await expect(documentBody.locator("a").filter({ hasText: "DANGEROUS_RELATIVE_LINK" })).toHaveCount(0);
  await expect(documentBody.locator('a[href="#"]').filter({ hasText: /RELATIVE_LINK/ })).toHaveCount(0);

  const targetRequest = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return request.method() === "GET" && url.pathname === "/v1/documents/doc-relative";
  });
  await resolved.click();
  await targetRequest;
  await expect(page).toHaveURL(/\/documents\/doc-relative$/);
  await expect(page.getByTestId("document-body")).toContainText("DOCUMENT_BODY_MARKER");
});

async function openOverviewCategory(page: Page, title: string) {
  const category = page.getByTestId("overview-category").filter({ hasText: title });
  if ((await category.getAttribute("open")) === null) {
    await category.locator("summary").click();
  }
  await expect(category.getByTestId("overview-document-list")).toBeVisible();
}

async function visibleOverviewDocumentIndexes(page: Page) {
  const texts = await page.getByTestId("overview-document").allTextContents();
  return texts.map((text) => {
    const match = text.match(/REFERENCE_DOCUMENT_(\d{3})/);
    if (!match) throw new Error(`Overview document marker missing from ${JSON.stringify(text)}`);
    return Number(match[1]);
  });
}
