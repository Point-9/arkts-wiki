import type { ReactNode } from "react";

export type TruthFieldVariant =
  | "value"
  | "approval"
  | "upstream-status"
  | "has-more";

export type UpstreamUrlStatus =
  | "resolved"
  | "missing"
  | "pending_admin"
  | "not_applicable";

export interface TruthFieldProps {
  label: string;
  value?: ReactNode;
  variant?: TruthFieldVariant;
  nullText?: string;
  className?: string;
  testId?: string;
}

interface FormattedTruth {
  content: ReactNode;
  state: string;
}

const UPSTREAM_STATUS_LABELS: Record<UpstreamUrlStatus, string> = {
  resolved: "已解析（resolved）",
  missing: "缺失（missing）",
  pending_admin: "等待管理员补录（pending_admin）",
  not_applicable: "不适用（not_applicable）",
};

const APPROVAL_LABELS: Record<string, string> = {
  approved: "已批准（approved）",
  pending: "待审批（pending）",
  denied: "已拒绝（denied）",
  not_applicable: "不适用（not_applicable）",
};

/**
 * Renders nullable facts without hiding or inventing values. Use the semantic
 * variants for fields whose null values have contract-specific meanings.
 */
export function TruthField({
  label,
  value,
  variant = "value",
  nullText,
  className = "",
  testId = "truth-field",
}: TruthFieldProps) {
  const formatted = formatTruth(value, variant, nullText);

  return (
    <div
      className={joinClassNames("truth-field", `truth-field--${variant}`, className)}
      data-state={formatted.state}
      data-testid={testId}
      role="group"
      aria-label={label}
    >
      <span className="truth-field__label">{label}</span>
      <span className="truth-field__value">{formatted.content}</span>
    </div>
  );
}

function formatTruth(
  value: ReactNode,
  variant: TruthFieldVariant,
  nullText?: string,
): FormattedTruth {
  if (variant === "has-more") return formatHasMore(value);
  if (variant === "upstream-status") return formatUpstreamStatus(value);
  if (variant === "approval") return formatApproval(value, nullText);

  if (isMissing(value)) {
    return { content: nullText ?? "尚未提供", state: "missing" };
  }
  if (typeof value === "boolean") {
    return { content: value ? "是" : "否", state: value ? "true" : "false" };
  }
  return { content: value, state: "provided" };
}

function formatHasMore(value: ReactNode): FormattedTruth {
  if (value === true || value === "true") {
    return { content: "有更多结果", state: "true" };
  }
  if (value === false || value === "false") {
    return { content: "没有更多结果", state: "false" };
  }
  return { content: "未知", state: "unknown" };
}

function formatUpstreamStatus(value: ReactNode): FormattedTruth {
  if (typeof value === "string" && value in UPSTREAM_STATUS_LABELS) {
    const status = value as UpstreamUrlStatus;
    return { content: UPSTREAM_STATUS_LABELS[status], state: status };
  }
  if (isMissing(value)) {
    return { content: "状态尚未提供", state: "unknown" };
  }
  return {
    content: `未知来源链接状态（${String(value)}）`,
    state: "unknown",
  };
}

function formatApproval(value: ReactNode, nullText?: string): FormattedTruth {
  if (isMissing(value)) {
    return { content: nullText ?? "尚未审批", state: "unreviewed" };
  }
  if (typeof value === "string" && value in APPROVAL_LABELS) {
    return { content: APPROVAL_LABELS[value], state: value };
  }
  return { content: value, state: "provided" };
}

function isMissing(value: ReactNode) {
  return value == null || (typeof value === "string" && value.trim() === "");
}

function joinClassNames(...values: string[]) {
  return values.filter(Boolean).join(" ");
}
