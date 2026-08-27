import createClient from "openapi-fetch";

import type { components, paths } from "./generated";
import { asRecord, isRecord, readString } from "./records";

export type FilterPayload = components["schemas"]["FilterPayload"];
export type SearchPayload = components["schemas"]["SearchPayload"];
export type AskPayload = components["schemas"]["AskPayload"];
export type SaveDraftPayload = components["schemas"]["SaveDraftPayload"];
export type ResolvePayload = components["schemas"]["ResolvePayload"];
export type ReviewPayload = components["schemas"]["ReviewPayload"];
export type LifecyclePayload = components["schemas"]["LifecyclePayload"];
export type ManualUploadPayload = components["schemas"]["ManualUploadPayload"];
export type ManualActionPayload = components["schemas"]["ManualActionPayload"];
export type ManualAction = components["schemas"]["ManualAction"];
export type ManualMetadataPayload = components["schemas"]["ManualMetadataPayload"];
export type ManualDraft = components["schemas"]["ManualDraftResponse"];
export type ManualDetail = components["schemas"]["ManualDetailResponse"];
export type ManualQueueItem = components["schemas"]["ManualQueueItemResponse"];
export type ReviewQueue = components["schemas"]["ReviewQueueResponse"];
export type ManualBatchResult = components["schemas"]["ManualBatchResponse"];
export type RetrievalStatus = components["schemas"]["RetrievalStatusResponse"];
export type PublicationJob = components["schemas"]["PublicationJobResponse"];
export type AuthSession = components["schemas"]["AuthSessionResponse"];
export type LoginPayload = components["schemas"]["LoginPayload"];
export type LogoutResponse = components["schemas"]["LogoutResponse"];
export type HTTPValidationError = components["schemas"]["HTTPValidationError"];
export type DocumentLinksPayload = components["schemas"]["DocumentLinksPayload"];
export type DocumentLinksResponse = components["schemas"]["DocumentLinksResponse"];

/** Relative in production and proxied to port 8000 by Vite during development. */
export const API_BASE_URL = "";

export const apiClient = createClient<paths>({
  baseUrl: API_BASE_URL,
  credentials: "same-origin",
});

export const AUTH_REQUIRED_EVENT = "arkts-wiki:auth-required";

export class ApiRequestError extends Error {
  readonly status: number;
  readonly detail: unknown;
  readonly response: Response;

  constructor(operation: string, response: Response, detail: unknown) {
    super(
      `${operation} failed with HTTP ${response.status}${
        response.statusText ? ` ${response.statusText}` : ""
      }`,
    );
    this.name = "ApiRequestError";
    this.status = response.status;
    this.detail = detail;
    this.response = response;
  }
}

type RequestResult<T = unknown> = {
  data?: T;
  error?: unknown;
  response: Response;
};

function unwrap<T>(result: RequestResult<T>, operation: string): T {
  if (!result.response.ok || result.error !== undefined) {
    const error = new ApiRequestError(operation, result.response, result.error);
    if (error.status === 401 && typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT, { detail: error }));
    }
    throw error;
  }
  if (result.data === undefined) {
    throw new TypeError(`${operation} response did not contain a body`);
  }
  return result.data;
}

function unwrapRecord(
  result: RequestResult,
  operation: string,
): Record<string, unknown> {
  return asRecord(unwrap(result, operation), `${operation} response`);
}

export function describeApiError(reason: unknown): string {
  if (!(reason instanceof Error)) return String(reason);
  if (!(reason instanceof ApiRequestError) || !isRecord(reason.detail)) {
    return reason.message;
  }

  const detail = reason.detail;
  const message = readString(detail, "message")
    || readString(detail, "error")
    || (typeof detail.detail === "string" ? detail.detail : undefined)
    || readString(detail, "code")
    || reason.message;
  const facts = [
    readString(detail, "stage") ? `阶段 ${readString(detail, "stage")}` : undefined,
    readString(detail, "code") && readString(detail, "code") !== message
      ? `代码 ${readString(detail, "code")}`
      : undefined,
    readString(detail, "request_id") ? `请求 ${readString(detail, "request_id")}` : undefined,
  ].filter(Boolean);
  return facts.length ? `${message}（${facts.join(" · ")}）` : message;
}

export function isAuthenticationError(reason: unknown): boolean {
  return reason instanceof ApiRequestError && reason.status === 401;
}

export async function login(payload: LoginPayload): Promise<AuthSession> {
  return unwrap(
    await apiClient.POST("/v1/auth/login", { body: payload }),
    "POST /v1/auth/login",
  );
}

export async function getSession(): Promise<AuthSession> {
  return unwrap(
    await apiClient.GET("/v1/auth/session"),
    "GET /v1/auth/session",
  );
}

export async function logout(): Promise<LogoutResponse> {
  return unwrap(
    await apiClient.POST("/v1/auth/logout"),
    "POST /v1/auth/logout",
  );
}

export async function getCapabilities(): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/capabilities"),
    "GET /v1/capabilities",
  );
}

export async function search(
  payload: SearchPayload,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.POST("/v1/search", { body: payload }),
    "POST /v1/search",
  );
}

export async function saveDraft(
  payload: SaveDraftPayload,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.POST("/v1/ai/drafts", { body: payload }),
    "POST /v1/ai/drafts",
  );
}

export async function getOverview(
  language = "zh-CN",
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/overview", {
      params: { query: { language } },
    }),
    "GET /v1/overview",
  );
}

export async function getOverviewCategory(
  category: string,
  options: { language?: string; limit?: number; offset?: number } = {},
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/overview/{category}", {
      params: {
        path: { category },
        query: {
          language: options.language ?? "zh-CN",
          limit: options.limit ?? 50,
          offset: options.offset ?? 0,
        },
      },
    }),
    "GET /v1/overview/{category}",
  );
}

export async function getDocument(
  documentId: string,
  includeBody = true,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/documents/{document_id}", {
      params: {
        path: { document_id: documentId },
        query: { body: includeBody },
      },
    }),
    "GET /v1/documents/{document_id}",
  );
}

export async function resolveDocumentLinks(
  documentId: string,
  payload: DocumentLinksPayload,
  signal?: AbortSignal,
): Promise<DocumentLinksResponse> {
  return unwrap(
    await apiClient.POST("/v1/documents/{document_id}/resolve-links", {
      params: { path: { document_id: documentId } },
      body: payload,
      signal,
    }),
    "POST /v1/documents/{document_id}/resolve-links",
  );
}

export async function getSymbol(
  symbolId: string,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/symbols/{symbol_id}", {
      params: { path: { symbol_id: symbolId } },
    }),
    "GET /v1/symbols/{symbol_id}",
  );
}

export async function findSymbols(
  name: string,
  limit = 50,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/symbols", {
      params: { query: { name, limit } },
    }),
    "GET /v1/symbols",
  );
}

export async function resolveUrl(
  payload: ResolvePayload,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.POST("/v1/resolve", { body: payload }),
    "POST /v1/resolve",
  );
}

export async function getCatalogSources(): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/sources"),
    "GET /v1/catalog/sources",
  );
}

export async function getCatalogExclusions(
  status?: string | null,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/exclusions", {
      params: { query: { status } },
    }),
    "GET /v1/catalog/exclusions",
  );
}

export async function getDedupClusters(): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/dedup-clusters"),
    "GET /v1/catalog/dedup-clusters",
  );
}

export async function getCatalogReleases(): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/releases"),
    "GET /v1/catalog/releases",
  );
}

export async function getCatalogGaps(
  status?: string | null,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/gaps", {
      params: { query: { status } },
    }),
    "GET /v1/catalog/gaps",
  );
}

export async function getCatalogHealth(): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/catalog/health"),
    "GET /v1/catalog/health",
  );
}

export async function getReviewQueue(
  status?: string | null,
  limit = 100,
): Promise<ReviewQueue> {
  return unwrap(
    await apiClient.GET("/v1/admin/review-queue", {
      params: { query: { status, limit } },
    }),
    "GET /v1/admin/review-queue",
  );
}

export async function reviewDocument(
  documentId: string,
  payload: ReviewPayload,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.POST("/v1/admin/documents/{document_id}/review", {
      params: { path: { document_id: documentId } },
      body: payload,
    }),
    "POST /v1/admin/documents/{document_id}/review",
  );
}

export async function transitionDocumentLifecycle(
  documentId: string,
  payload: LifecyclePayload,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.POST("/v1/admin/documents/{document_id}/lifecycle", {
      params: { path: { document_id: documentId } },
      body: payload,
    }),
    "POST /v1/admin/documents/{document_id}/lifecycle",
  );
}

export async function getAudit(
  objectId: string,
): Promise<Record<string, unknown>> {
  return unwrapRecord(
    await apiClient.GET("/v1/admin/audit/{object_id}", {
      params: { path: { object_id: objectId } },
    }),
    "GET /v1/admin/audit/{object_id}",
  );
}

export async function uploadManualDocument(
  payload: ManualUploadPayload,
): Promise<ManualDraft> {
  return unwrap(
    await apiClient.POST("/v1/manual/documents", { body: payload }),
    "POST /v1/manual/documents",
  );
}

export async function uploadManualDocumentsBatch(
  payload: ManualUploadPayload[],
): Promise<ManualBatchResult> {
  return unwrap(
    await apiClient.POST("/v1/manual/documents/batch", { body: payload }),
    "POST /v1/manual/documents/batch",
  );
}

export async function actOnManualDocument(
  manualDocumentId: string,
  action: ManualAction,
  payload: ManualActionPayload,
): Promise<components["schemas"]["ManualStateResponse"] | PublicationJob> {
  return unwrap(
    await apiClient.POST(
      "/v1/manual/documents/{manual_document_id}/{action}",
      {
        params: {
          path: { manual_document_id: manualDocumentId, action },
        },
        body: payload,
      },
    ),
    "POST /v1/manual/documents/{manual_document_id}/{action}",
  );
}

export async function getManualDocument(
  manualDocumentId: string,
): Promise<ManualDetail> {
  return unwrap(
    await apiClient.GET("/v1/manual/documents/{manual_document_id}", {
      params: { path: { manual_document_id: manualDocumentId } },
    }),
    "GET /v1/manual/documents/{manual_document_id}",
  );
}

export async function getPublishJob(jobId: string): Promise<PublicationJob> {
  return unwrap(
    await apiClient.GET("/v1/admin/publish-jobs/{job_id}", {
      params: { path: { job_id: jobId } },
    }),
    "GET /v1/admin/publish-jobs/{job_id}",
  );
}

export async function getPublishJobs(
  manualDocumentId?: string | null,
  limit = 100,
): Promise<PublicationJob[]> {
  const response = unwrap(
    await apiClient.GET("/v1/admin/publish-jobs", {
      params: { query: { manual_document_id: manualDocumentId, limit } },
    }),
    "GET /v1/admin/publish-jobs",
  );
  return response.jobs;
}

export async function retryPublishJob(jobId: string): Promise<PublicationJob> {
  return unwrap(
    await apiClient.POST("/v1/admin/publish-jobs/{job_id}/retry", {
      params: { path: { job_id: jobId } },
    }),
    "POST /v1/admin/publish-jobs/{job_id}/retry",
  );
}
