import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ManualDetail, ManualQueueItem } from "../api/client";
import { ReviewPage } from "./ReviewPage";

const api = vi.hoisted(() => ({
  actOnManualDocument: vi.fn(),
  getAudit: vi.fn(),
  getManualDocument: vi.fn(),
  getPublishJob: vi.fn(),
  getReviewQueue: vi.fn(),
  retryPublishJob: vi.fn(),
}));

vi.mock("../api/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("../api/client")>();
  return {
    ...original,
    actOnManualDocument: api.actOnManualDocument,
    getAudit: api.getAudit,
    getManualDocument: api.getManualDocument,
    getPublishJob: api.getPublishJob,
    getReviewQueue: api.getReviewQueue,
    retryPublishJob: api.retryPublishJob,
  };
});

vi.mock("../auth/AuthProvider", () => ({
  useAuth: () => ({
    status: "authenticated",
    session: {
      principal_id: "admin",
      roles: ["admin", "editor", "reviewer", "release_manager"],
      capabilities: [
        "manual:read", "manual:review", "manual:publish", "manual:lifecycle",
        "publication:read", "publication:retry",
      ],
    },
  }),
}));

const itemA = queueItem("manual-a", "revision-a", "Document A");
const itemB = queueItem("manual-b", "revision-b", "Document B");

describe("ReviewPage selection binding", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.getReviewQueue.mockResolvedValue({ documents: [itemA, itemB] });
    api.getAudit.mockResolvedValue({ events: [] });
  });

  it("discards a late detail response and clears review evidence on selection change", async () => {
    const detailA = deferred<ManualDetail>();
    const detailB = deferred<ManualDetail>();
    api.getManualDocument.mockImplementation((manualId: string) => (
      manualId === "manual-a" ? detailA.promise : detailB.promise
    ));

    render(<MemoryRouter><ReviewPage /></MemoryRouter>);
    const buttonA = await screen.findByRole("button", { name: /Document A/ });
    const buttonB = await screen.findByRole("button", { name: /Document B/ });

    fireEvent.click(buttonA);
    const reason = screen.getByPlaceholderText(/依据、修订意见/);
    const basis = screen.getByPlaceholderText(/内部原创并允许/);
    fireEvent.change(reason, { target: { value: "reason for A" } });
    fireEvent.change(basis, { target: { value: "basis for A" } });

    fireEvent.click(buttonB);
    expect(screen.getByPlaceholderText(/依据、修订意见/)).toHaveValue("");
    expect(screen.getByPlaceholderText(/内部原创并允许/)).toHaveValue("");
    detailB.resolve(detail(itemB, "B candidate body"));
    expect(await screen.findByText("B candidate body")).toBeInTheDocument();

    // A's original request returns after B and must never replace B's bound detail.
    detailA.resolve(detail(itemA, "LATE A BODY"));
    await waitFor(() => expect(screen.queryByText("LATE A BODY")).not.toBeInTheDocument());
    expect(screen.getByText("B candidate body")).toBeInTheDocument();
  });

  it("keeps governance actions locked until matching detail is loaded", async () => {
    const pending = deferred<ManualDetail>();
    api.getManualDocument.mockReturnValue(pending.promise);
    render(<MemoryRouter><ReviewPage /></MemoryRouter>);

    fireEvent.click(await screen.findByRole("button", { name: /Document A/ }));
    expect(screen.getByRole("button", { name: "批准并发布" })).toBeDisabled();
    expect(screen.getByText(/操作已锁定/)).toBeInTheDocument();

    pending.resolve(detail(itemA, "verified candidate"));
    await waitFor(() => expect(screen.getByRole("button", { name: "批准并发布" })).toBeEnabled());
  });
});

function queueItem(manualId: string, revisionId: string, title: string): ManualQueueItem {
  return {
    manual_document_id: manualId,
    document_id: `document-${manualId}`,
    revision_id: revisionId,
    active_revision_id: null,
    state: "in_review",
    review_status: "in_review",
    title,
    repo_path: "manual/internal",
    file_path: `${manualId}.md`,
    metadata: {
      title,
      author: "author",
      platforms: ["openharmony"],
      api_levels: [12],
      language: "zh-CN",
      doc_type: "guide",
      authorization: "pending",
      edited_at: "2026-01-05T00:00:00Z",
      source_kind: "manual_internal",
      authority_level: "C",
      corpus_dialect: "openharmony",
    },
    uploaded_by: "editor",
    edited_at: "2026-01-05T00:00:00Z",
    retrieval_status: { status: "not_published", job_id: null, candidate_release_id: null, error_code: null },
  } as ManualQueueItem;
}

function detail(item: ManualQueueItem, content: string): ManualDetail {
  return {
    ...item,
    searchable: false,
    active_release_id: null,
    content,
    preview: { title: item.title || "", sections: 1, chunks: 1, chars: content.length, outline: [], first_chunks: [] },
    history: [],
  } as ManualDetail;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}
