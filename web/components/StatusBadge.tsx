import type { ReactNode } from "react";

export type StatusBadgeKind =
  | "outdated"
  | "deprecated"
  | "candidate"
  | "community"
  | "ai-draft"
  | "experimental"
  | "draft"
  | "unreviewed"
  | "pending-review"
  | "approved"
  | "rejected"
  | "published"
  | "withdrawn"
  | "archived"
  | "queued"
  | "snapshotting"
  | "building"
  | "validating"
  | "activating"
  | "failed"
  | "blocked"
  | "unknown";

export interface StatusBadgeProps {
  /** Service value or one of the canonical UI status kinds. */
  kind: StatusBadgeKind | string | null | undefined;
  label?: ReactNode;
  ariaLabel?: string;
  className?: string;
  testId?: string;
}

const STATUS_LABELS: Record<StatusBadgeKind, string> = {
  outdated: "过时",
  deprecated: "废弃",
  candidate: "候选",
  community: "社区",
  "ai-draft": "AI 草稿",
  experimental: "实验性",
  draft: "草稿",
  unreviewed: "尚未审核",
  "pending-review": "待审核",
  approved: "已批准",
  rejected: "已退回",
  published: "已发布",
  withdrawn: "已撤回",
  archived: "已归档",
  queued: "已排队",
  snapshotting: "生成候选快照",
  building: "构建索引",
  validating: "验证候选",
  activating: "正在激活",
  failed: "发布失败",
  blocked: "发布受阻",
  unknown: "状态尚未提供",
};

/**
 * A truth-preserving status marker. In particular, the five governance states
 * called out by UI-002 always receive distinct classes and data-kind values.
 */
export function StatusBadge({
  kind,
  label,
  ariaLabel,
  className = "",
  testId = "status-badge",
}: StatusBadgeProps) {
  const normalizedKind = normalizeStatusKind(kind);
  const fallbackLabel = getFallbackLabel(kind, normalizedKind);

  return (
    <span
      className={joinClassNames(
        "status-badge",
        `status-badge--${normalizedKind}`,
        className,
      )}
      data-kind={normalizedKind}
      data-testid={testId}
      aria-label={ariaLabel ?? `状态：${fallbackLabel}`}
    >
      {label ?? fallbackLabel}
    </span>
  );
}

function normalizeStatusKind(value: StatusBadgeProps["kind"]): StatusBadgeKind {
  if (value == null || value.trim() === "") return "unknown";

  const normalized = value.trim().toLowerCase().replaceAll("_", "-");
  switch (normalized) {
    case "outdated":
    case "stale":
    case "obsolete":
      return "outdated";
    case "deprecated":
    case "discarded":
      return "deprecated";
    case "candidate":
      return "candidate";
    case "community":
      return "community";
    case "ai-draft":
    case "generated-draft":
      return "ai-draft";
    case "experimental":
      return "experimental";
    case "draft":
      return "draft";
    case "unreviewed":
      return "unreviewed";
    case "pending":
    case "pending-review":
    case "in-review":
      return "pending-review";
    case "approved":
      return "approved";
    case "rejected":
      return "rejected";
    case "published":
    case "active":
      return "published";
    case "withdrawn":
    case "retracted":
      return "withdrawn";
    case "archived":
      return "archived";
    case "queued":
      return "queued";
    case "snapshotting":
      return "snapshotting";
    case "building":
      return "building";
    case "validating":
      return "validating";
    case "activating":
      return "activating";
    case "failed":
      return "failed";
    case "blocked":
      return "blocked";
    default:
      return "unknown";
  }
}

function getFallbackLabel(
  rawKind: StatusBadgeProps["kind"],
  normalizedKind: StatusBadgeKind,
) {
  if (normalizedKind !== "unknown") return STATUS_LABELS[normalizedKind];
  if (rawKind == null || rawKind.trim() === "") return STATUS_LABELS.unknown;

  // Preserve an unfamiliar service value instead of replacing it with a more
  // reassuring status. This makes contract drift visible to users and tests.
  return `未知状态（${rawKind}）`;
}

function joinClassNames(...values: string[]) {
  return values.filter(Boolean).join(" ");
}
