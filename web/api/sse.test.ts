import { describe, expect, it, vi } from "vitest";

import { AIStreamError, streamAIResponse } from "./sse";

const encoder = new TextEncoder();

describe("AI SSE contract", () => {
  it("decodes UTF-8 and event boundaries split across chunks", async () => {
    const chunks = [
      "event: delta\ndata: {\"text\":\"正",
      "文\"}\n\nevent: response\ndata: {\"contract_version\":\"ai-response-contract-1.0.0\",",
      "\"content\":\"正文 [1]\",\"request_id\":\"req-1\",\"citations\":[{\"index\":1,\"title\":\"文档\",\"snapshot_url\":\"/snap/1\",\"result_kind\":\"chunk\",\"chunk_id\":\"chunk-1\"}]}\n\n",
    ];
    const deltas: string[] = [];
    const response = await streamAIResponse(
      { question: "test", user_material: "" },
      (text) => { deltas.push(text); },
      { fetch: vi.fn(async () => streamResponse(chunks)) as unknown as typeof fetch },
    );
    expect(deltas).toEqual(["正文"]);
    expect(response.content).toBe("正文 [1]");
    expect(response.citations?.[0].chunk_id).toBe("chunk-1");
  });

  it("terminates on an SSE error instead of appending it as body text", async () => {
    const deltas: string[] = [];
    const promise = streamAIResponse(
      { question: "test", user_material: "" },
      (text) => { deltas.push(text); },
      {
        fetch: vi.fn(async () => streamResponse([
          "event: delta\ndata: {\"text\":\"partial\"}\n\n",
          "event: error\ndata: {\"contract_version\":\"ai-error-contract-1.0.0\",\"error_code\":\"model_unavailable\",\"http_status\":503,\"message\":\"暂不可用\",\"retryable\":true,\"retry_after\":30,\"request_id\":\"req-2\"}\n\n",
        ])) as unknown as typeof fetch,
      },
    );
    await expect(promise).rejects.toBeInstanceOf(AIStreamError);
    expect(deltas).toEqual(["partial"]);
    await promise.catch((error: AIStreamError) => {
      expect(error.detail.error_code).toBe("model_unavailable");
      expect(error.message).toBe("暂不可用");
    });
  });
});

function streamResponse(chunks: string[]) {
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  }), { status: 200, headers: { "content-type": "text/event-stream; charset=utf-8" } });
}
