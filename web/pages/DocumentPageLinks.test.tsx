import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as api from "../api/client";
import { DocumentPage } from "./DocumentPage";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return {
    ...actual,
    getDocument: vi.fn(),
    resolveDocumentLinks: vi.fn(),
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DocumentPage Markdown link resolution", () => {
  it("collects links across all chunks and resolves them with one batch request", async () => {
    vi.mocked(api.getDocument).mockResolvedValue({
      document_id: "doc-source",
      revision_id: "rev-source",
      title: "Source document",
      metadata: {
        title: "Source document",
        lifecycle_state: "published",
        upstream_url: "https://upstream.example/docs/source.md",
        upstream_url_status: "resolved",
      },
      outline: [],
      body: [
        {
          chunk_id: "chunk-1",
          chunk_index: 0,
          text: "[Guide](guide.md) [Duplicate](guide.md)",
        },
        {
          chunk_id: "chunk-2",
          chunk_index: 1,
          text: "[Missing](missing.md) [External](https://example.com) ![Image](figure.png)",
        },
      ],
      translations: [],
      revisions: [],
      related: [],
      dedup_cluster: null,
    });
    vi.mocked(api.resolveDocumentLinks).mockResolvedValue({
      document_id: "doc-source",
      links: [
        {
          source_href: "guide.md",
          kind: "relative",
          status: "resolved",
          resolved_href: "/documents/doc-guide",
          target_document_id: "doc-guide",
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
          fallback_href: "https://upstream.example/docs/missing.md",
          message: "TARGET_NOT_INDEXED",
        },
      ],
    });

    render(
      <MemoryRouter initialEntries={["/documents/doc-source"]}>
        <Routes>
          <Route path="/documents/:documentId" element={<DocumentPage />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(api.resolveDocumentLinks).toHaveBeenCalledTimes(1));
    expect(api.resolveDocumentLinks).toHaveBeenCalledWith(
      "doc-source",
      { hrefs: ["guide.md", "missing.md"] },
      expect.any(AbortSignal),
    );
    expect(await screen.findByRole("link", { name: "Guide" })).toHaveAttribute(
      "href",
      "/documents/doc-guide",
    );
    expect(screen.getByRole("link", { name: /Missing/ })).toHaveAttribute(
      "href",
      "https://upstream.example/docs/missing.md",
    );
    expect(screen.getByRole("link", { name: "External" })).toHaveAttribute(
      "href",
      "https://example.com/",
    );
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
