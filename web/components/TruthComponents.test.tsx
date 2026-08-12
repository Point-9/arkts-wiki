import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { NoticeStack } from "./NoticeStack";
import { StatusBadge } from "./StatusBadge";
import { TruthField } from "./TruthField";

describe("truth-preserving presentation components", () => {
  it("keeps the five governance statuses visually and semantically distinct", () => {
    render(
      <div>
        <StatusBadge kind="outdated" />
        <StatusBadge kind="deprecated" />
        <StatusBadge kind="candidate" />
        <StatusBadge kind="community" />
        <StatusBadge kind="ai-draft" />
      </div>,
    );
    const badges = screen.getAllByTestId("status-badge");
    expect(badges.map((badge) => badge.dataset.kind)).toEqual([
      "outdated", "deprecated", "candidate", "community", "ai-draft",
    ]);
    expect(new Set(badges.map((badge) => badge.className)).size).toBe(5);
  });

  it("keeps publication progress and terminal failures explicit", () => {
    render(
      <div>
        <StatusBadge kind="queued" />
        <StatusBadge kind="building" />
        <StatusBadge kind="validating" />
        <StatusBadge kind="activating" />
        <StatusBadge kind="failed" />
        <StatusBadge kind="blocked" />
      </div>,
    );
    expect(screen.getByText("已排队")).toBeInTheDocument();
    expect(screen.getByText("构建索引")).toBeInTheDocument();
    expect(screen.getByText("验证候选")).toBeInTheDocument();
    expect(screen.getByText("正在激活")).toBeInTheDocument();
    expect(screen.getByText("发布失败")).toBeInTheDocument();
    expect(screen.getByText("发布受阻")).toBeInTheDocument();
  });

  it("renders contract-specific null semantics without reassuring defaults", () => {
    render(
      <div>
        <TruthField label="许可" value={null} variant="approval" testId="approval" />
        <TruthField label="外链" value="pending_admin" variant="upstream-status" testId="upstream" />
        <TruthField label="更多" value={null} variant="has-more" testId="more" />
      </div>,
    );
    expect(screen.getByTestId("approval")).toHaveTextContent("尚未审批");
    expect(screen.getByTestId("upstream")).toHaveTextContent("pending_admin");
    expect(screen.getByTestId("more")).toHaveTextContent("未知");
    expect(screen.getByTestId("more")).not.toHaveTextContent("没有更多");
  });

  it("shows every gap and degradation notice", () => {
    render(
      <NoticeStack
        gapNotices={["HarmonyOS 商用口径尚未覆盖", "DevEco 证据缺失"]}
        degradationNotices={[{
          code: "search_capability_degraded",
          requested_capability: "vector",
          applied_capability: null,
          impact: "语义召回暂不可用",
        }]}
      />,
    );
    expect(within(screen.getByTestId("gap-notices")).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByTestId("degradation-notice")).toHaveTextContent("语义召回暂不可用");
    expect(screen.getByTestId("degradation-notice")).toHaveTextContent("未应用替代能力");
  });
});
