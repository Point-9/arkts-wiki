import { afterEach, describe, expect, it } from "vitest";

import type { AIResponse } from "../api/sse";
import {
  clearPendingAiDraft,
  readPendingAiDraft,
  rememberPendingAiDraft,
} from "./pendingAiDraft";

const RESPONSE = {
  contract_version: "ai-response-1.0.0",
  content: "answer",
  request_id: "request-pending",
  citations: [],
  notices: [],
} as unknown as AIResponse;

describe("pending AI draft memory", () => {
  afterEach(() => clearPendingAiDraft());

  it("survives an in-app route unmount without using browser storage", () => {
    rememberPendingAiDraft("original question", RESPONSE);

    expect(readPendingAiDraft()).toMatchObject({
      question: "original question",
      response: RESPONSE,
    });
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("only clears the matching saved response", () => {
    rememberPendingAiDraft("original question", RESPONSE);
    clearPendingAiDraft("another-request");
    expect(readPendingAiDraft()).not.toBeNull();

    clearPendingAiDraft(RESPONSE.request_id);
    expect(readPendingAiDraft()).toBeNull();
  });
});
