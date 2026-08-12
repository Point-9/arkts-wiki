import type { AISRSG as GeneratedAIError } from "./ai-error.generated";
import type { AISRSG as GeneratedAIResponse } from "./ai-response.generated";
import {
  API_BASE_URL,
  ApiRequestError,
  type AskPayload,
} from "./client";
import { asRecord, isRecord, readString } from "./records";

export type AIResponse = GeneratedAIResponse;
export type AIError = GeneratedAIError;

export type AIStreamOptions = {
  signal?: AbortSignal;
  fetch?: typeof globalThis.fetch;
};

export type DeltaCallback = (text: string) => void | Promise<void>;

export class AIStreamError extends Error {
  readonly detail: AIError;

  constructor(detail: AIError) {
    super(detail.message);
    this.name = "AIStreamError";
    this.detail = detail;
  }
}

type ParsedEvent = {
  name: string;
  data: string;
};

/**
 * A line-oriented SSE decoder. Both UTF-8 code points and SSE lines/events may
 * be split across arbitrary network chunks.
 */
class EventStreamDecoder {
  private buffer = "";
  private eventName = "";
  private dataLines: string[] = [];

  push(text: string, final = false): ParsedEvent[] {
    this.buffer += text;
    const events: ParsedEvent[] = [];

    while (true) {
      const boundary = this.findLineBoundary(final);
      if (!boundary) {
        break;
      }

      const line = this.buffer.slice(0, boundary.index);
      this.buffer = this.buffer.slice(boundary.index + boundary.length);
      this.acceptLine(line, events);
    }

    if (final && this.buffer.length > 0) {
      this.acceptLine(this.buffer, events);
      this.buffer = "";
    }
    if (final) {
      this.dispatch(events);
    }

    return events;
  }

  private findLineBoundary(
    final: boolean,
  ): { index: number; length: number } | undefined {
    for (let index = 0; index < this.buffer.length; index += 1) {
      const character = this.buffer[index];
      if (character === "\n") {
        return { index, length: 1 };
      }
      if (character !== "\r") {
        continue;
      }

      if (index + 1 < this.buffer.length) {
        return {
          index,
          length: this.buffer[index + 1] === "\n" ? 2 : 1,
        };
      }

      // Hold a trailing CR until the next chunk so CRLF is one terminator.
      return final ? { index, length: 1 } : undefined;
    }

    return undefined;
  }

  private acceptLine(line: string, events: ParsedEvent[]): void {
    if (line === "") {
      this.dispatch(events);
      return;
    }
    if (line.startsWith(":")) {
      return;
    }

    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      this.eventName = value;
    } else if (field === "data") {
      this.dataLines.push(value);
    }
  }

  private dispatch(events: ParsedEvent[]): void {
    if (this.dataLines.length > 0) {
      events.push({
        name: this.eventName || "message",
        data: this.dataLines.join("\n"),
      });
    }
    this.eventName = "";
    this.dataLines = [];
  }
}

const AI_ERROR_CODES = new Set<AIError["error_code"]>([
  "authentication_failed",
  "authorization_denied",
  "quota_exceeded",
  "policy_blocked",
  "timeout",
  "model_unavailable",
  "internal_error",
]);

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

function isOptionalString(record: Record<string, unknown>, key: string): boolean {
  return !(key in record) || typeof record[key] === "string";
}

function isCitation(value: unknown): boolean {
  if (!isRecord(value)) {
    return false;
  }

  const resultKind = value.result_kind;
  const commonFieldsAreValid =
    Number.isInteger(value.index) &&
    typeof value.index === "number" &&
    value.index >= 1 &&
    isNonEmptyString(value.title) &&
    isNonEmptyString(value.snapshot_url) &&
    (resultKind === "chunk" || resultKind === "symbol");
  if (!commonFieldsAreValid) {
    return false;
  }

  if (resultKind === "chunk" && typeof value.chunk_id !== "string") {
    return false;
  }
  if (resultKind === "symbol" && typeof value.symbol_id !== "string") {
    return false;
  }

  return [
    "document_id",
    "revision_id",
    "chunk_id",
    "symbol_id",
    "section_path",
    "locator",
    "applicable_version",
    "upstream_url",
    "source_commit",
    "manual_revision",
    "authority_level",
    "lifecycle_state",
  ].every((key) => isOptionalString(value, key));
}

function isOptionalNonEmptyArray(
  record: Record<string, unknown>,
  key: string,
  guard: (item: unknown) => boolean,
): boolean {
  if (!(key in record)) {
    return true;
  }
  const value = record[key];
  return Array.isArray(value) && value.length > 0 && value.every(guard);
}

function isAIResponse(value: unknown): value is AIResponse {
  if (!isRecord(value)) {
    return false;
  }

  return (
    value.contract_version === "ai-response-contract-1.0.0" &&
    isNonEmptyString(value.content) &&
    isNonEmptyString(value.request_id) &&
    isOptionalNonEmptyArray(value, "citations", isCitation) &&
    isOptionalNonEmptyArray(value, "follow_up_questions", isNonEmptyString) &&
    isOptionalNonEmptyArray(value, "notices", isNonEmptyString) &&
    (!("diagnostics" in value) || isRecord(value.diagnostics))
  );
}

function isAIError(value: unknown): value is AIError {
  if (!isRecord(value)) {
    return false;
  }

  const retryAfter = value.retry_after;
  return (
    value.contract_version === "ai-error-contract-1.0.0" &&
    typeof value.error_code === "string" &&
    AI_ERROR_CODES.has(value.error_code as AIError["error_code"]) &&
    typeof value.http_status === "number" &&
    Number.isInteger(value.http_status) &&
    typeof value.message === "string" &&
    typeof value.retryable === "boolean" &&
    (retryAfter === null ||
      typeof retryAfter === "string" ||
      (typeof retryAfter === "number" && Number.isFinite(retryAfter))) &&
    isNonEmptyString(value.request_id)
  );
}

function parseEventData(event: ParsedEvent): unknown {
  try {
    return JSON.parse(event.data) as unknown;
  } catch (error) {
    throw new SyntaxError(
      `Invalid JSON in AI ${event.name} event: ${
        error instanceof Error ? error.message : String(error)
      }`,
    );
  }
}

async function handleEvent(
  event: ParsedEvent,
  onDelta: DeltaCallback,
): Promise<AIResponse | undefined> {
  // Unknown named events and default `message` events are forward-compatible
  // extensions; only the three frozen contract events affect this client.
  if (event.name === "delta") {
    const payload = asRecord(parseEventData(event), "AI delta event");
    const text = readString(payload, "text");
    if (text === undefined) {
      throw new TypeError("AI delta event must contain a string text field");
    }
    await onDelta(text);
    return undefined;
  }

  if (event.name === "response") {
    const payload = parseEventData(event);
    if (!isAIResponse(payload)) {
      throw new TypeError("AI response event does not match the generated contract");
    }
    return payload;
  }

  if (event.name === "error") {
    const payload = parseEventData(event);
    if (!isAIError(payload)) {
      throw new TypeError("AI error event does not match the generated contract");
    }
    throw new AIStreamError(payload);
  }

  return undefined;
}

async function readHttpError(response: Response): Promise<never> {
  let detail: unknown;
  try {
    const text = await response.text();
    detail = text ? (JSON.parse(text) as unknown) : undefined;
  } catch {
    detail = undefined;
  }

  if (isAIError(detail)) {
    throw new AIStreamError(detail);
  }
  throw new ApiRequestError("POST /v1/ai/ask", response, detail);
}

/** Stream the AI body deltas and resolve only when the final contract arrives. */
export async function streamAIResponse(
  payload: AskPayload,
  onDelta: DeltaCallback,
  options: AIStreamOptions = {},
): Promise<AIResponse> {
  const fetchImplementation = options.fetch ?? globalThis.fetch;
  const response = await fetchImplementation(`${API_BASE_URL}/v1/ai/ask`, {
    method: "POST",
    headers: {
      Accept: "text/event-stream",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(payload),
    signal: options.signal,
  });

  if (!response.ok) {
    return readHttpError(response);
  }

  const contentType = response.headers.get("content-type");
  if (contentType && !contentType.toLowerCase().startsWith("text/event-stream")) {
    throw new TypeError(`Expected text/event-stream, received ${contentType}`);
  }
  if (!response.body) {
    throw new TypeError("AI response has no readable stream body");
  }

  const reader = response.body.getReader();
  const textDecoder = new TextDecoder();
  const eventDecoder = new EventStreamDecoder();

  try {
    while (true) {
      const { done, value } = await reader.read();
      const text = done
        ? textDecoder.decode()
        : textDecoder.decode(value, { stream: true });
      const events = eventDecoder.push(text, done);

      for (const event of events) {
        const finalResponse = await handleEvent(event, onDelta);
        if (finalResponse) {
          await reader.cancel().catch(() => undefined);
          return finalResponse;
        }
      }

      if (done) {
        break;
      }
    }
  } finally {
    reader.releaseLock();
  }

  throw new Error("AI stream ended before a response event was received");
}
