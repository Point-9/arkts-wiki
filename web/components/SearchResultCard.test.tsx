import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { MemoryRouter } from "react-router-dom";

import type { Hit } from "../api/search.generated";
import { SearchResultCard } from "./SearchResultCard";

afterEach(cleanup);

describe("SearchResultCard document match count", () => {
  it("shows the number of folded chunk matches when a document matched more than once", () => {
    renderCard(makeHit({ document_match_count: 4 }));

    expect(screen.getByTestId("document-match-count")).toHaveTextContent("本次命中 4 处");
  });

  it("does not add a redundant label for a single chunk match", () => {
    renderCard(makeHit({ document_match_count: 1 }));

    expect(screen.queryByTestId("document-match-count")).not.toBeInTheDocument();
    expect(screen.queryByText("本次命中 1 处")).not.toBeInTheDocument();
  });

  it("does not show a document match label on a symbol result", () => {
    renderCard(makeHit({
      result_kind: "symbol",
      document_match_count: null,
      chunk_id: null,
      symbol_id: "symbol-1",
      symbol_name: "FixtureSymbol",
    }));

    expect(screen.queryByTestId("document-match-count")).not.toBeInTheDocument();
  });
});

function renderCard(hit: Hit) {
  return render(<MemoryRouter><SearchResultCard hit={hit} /></MemoryRouter>);
}

function makeHit(overrides: Partial<Hit> = {}): Hit {
  return {
    result_kind: "chunk",
    document_match_count: 1,
    document_id: "document-1",
    revision_id: "revision-1",
    chunk_id: "chunk-1",
    symbol_id: null,
    title: "Fixture document",
    symbol_name: null,
    section_path: "Fixture section",
    snippet: "Fixture snippet",
    highlights: [],
    locator: { page: null, printed_page: null, line_start: 1, line_end: 2, anchor: null },
    doc_type: "guide",
    authority_level: "A",
    language: "zh-CN",
    lifecycle_state: "published",
    version_status: "explicit",
    corpus_dialect: "openharmony",
    source_kind: "git",
    signature: null,
    platforms: ["openharmony"],
    api_level_range: null,
    arkts_language_version: null,
    version_evidence: null,
    arkts_language_version_evidence: null,
    license_status: null,
    upstream_url_status: "resolved",
    timestamps: { upstream_modified_at: null, fetched_at: null, indexed_at: null, manual_edited_at: null, last_checked_at: null },
    repo_path: "fixtures/docs",
    source_id: "fixture-source",
    source_commit: null,
    snapshot_url: "/snapshots/document-1#chunk-1",
    match_reason: null,
    dedup_cluster_id: null,
    recall_channels: ["keyword"],
    score: 1,
    ...overrides,
  } as Hit;
}
