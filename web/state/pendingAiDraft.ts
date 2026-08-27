import type { AIResponse } from "../api/sse";

export interface PendingAiDraft {
  question: string;
  response: AIResponse;
  createdAt: number;
}

const MAX_AGE_MS = 30 * 60 * 1_000;
let pending: PendingAiDraft | null = null;

/**
 * Keep an anonymous answer alive only across client-side routes in this tab.
 * This module deliberately does not touch Web Storage, IndexedDB, or the API.
 */
export function rememberPendingAiDraft(question: string, response: AIResponse): void {
  pending = { question, response, createdAt: Date.now() };
}

export function readPendingAiDraft(): PendingAiDraft | null {
  if (pending && Date.now() - pending.createdAt <= MAX_AGE_MS) return pending;
  pending = null;
  return null;
}

export function clearPendingAiDraft(requestId?: string): void {
  if (!requestId || pending?.response.request_id === requestId) pending = null;
}
