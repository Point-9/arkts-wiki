import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HealthPage } from "./HealthPage";

const api = vi.hoisted(() => ({
  getCatalogGaps: vi.fn(),
  getCatalogHealth: vi.fn(),
}));

vi.mock("../api/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("../api/client")>();
  return {
    ...original,
    getCatalogGaps: api.getCatalogGaps,
    getCatalogHealth: api.getCatalogHealth,
  };
});

const frozenHealth = {
  documents: 10_619,
  chunks: 164_631,
  symbols: 26_259,
  corpus_mode: "frozen",
  frozen_documents: 10_619,
  upstream_url_status: { resolved: 10_619 },
  license_status: { unregistered: 10_619 },
  review_status: { unreviewed: 10_619 },
};

describe("HealthPage frozen corpus semantics", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.getCatalogHealth.mockResolvedValue(frozenHealth);
  });

  it("does not double-count frozen governance placeholders as release blockers", async () => {
    api.getCatalogGaps.mockResolvedValue({
      gaps: [{ gap_id: "historical-gap", status: "closed", title: "历史缺口" }],
    });

    render(<HealthPage />);

    expect(await screen.findByText("冻结语料的历史治理状态已单独标注")).toBeInTheDocument();
    expect(screen.getByText(/21,238 项/)).toBeInTheDocument();
    expect(screen.getByText(/10,619 篇冻结文档/)).toBeInTheDocument();
    expect(screen.queryByText("已观察到发布或完整性阻塞")).not.toBeInTheDocument();
    expect(document.querySelector(".health-assessment")).toHaveAttribute("data-state", "frozen-advisory");
  });

  it("keeps a genuinely open gap blocking even when the corpus is frozen", async () => {
    api.getCatalogGaps.mockResolvedValue({
      gaps: [{
        gap_id: "open-gap",
        status: "open",
        title: "真实开放缺口",
        user_facing_note: "仍需处理",
      }],
    });

    render(<HealthPage />);

    expect(await screen.findByText("已观察到发布或完整性阻塞")).toBeInTheDocument();
    expect(screen.getByText(/开放缺口 1 个/)).toBeInTheDocument();
    expect(document.querySelector(".health-assessment")).toHaveAttribute("data-state", "blocked");
  });
});
