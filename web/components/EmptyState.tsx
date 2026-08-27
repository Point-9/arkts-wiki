import type { ReactNode } from "react";

export type EmptyStateKind =
  | "no-results"
  | "empty"
  | "not-found"
  | "forbidden"
  | "unavailable"
  | "error";

export interface EmptyStateProps {
  kind?: EmptyStateKind;
  title?: string;
  description?: ReactNode;
  action?: ReactNode;
  className?: string;
  testId?: string;
}

const DEFAULT_COPY: Record<
  EmptyStateKind,
  { title: string; description: string }
> = {
  "no-results": {
    title: "未找到足够相关的结果",
    description: "请补充适用版本、错误日志或代码上下文后重试。",
  },
  empty: {
    title: "暂无内容",
    description: "当前没有可展示的内容。",
  },
  "not-found": {
    title: "未找到该内容",
    description: "该内容可能尚未收录，或固定来源映射尚未建立。",
  },
  forbidden: {
    title: "无权查看",
    description: "当前身份没有查看此内容的权限。",
  },
  unavailable: {
    title: "暂时无法读取数据",
    description: "服务当前不可用，请稍后重试。",
  },
  error: {
    title: "请求未能完成",
    description: "请根据错误提示修正后重试。",
  },
};

/** A visible empty/error state; never substitutes low-relevance results. */
export function EmptyState({
  kind = "no-results",
  title,
  description,
  action,
  className = "",
  testId = "empty-state",
}: EmptyStateProps) {
  const copy = DEFAULT_COPY[kind];
  const isError = kind === "error" || kind === "unavailable";

  return (
    <section
      className={joinClassNames("empty-state", `empty-state--${kind}`, className)}
      data-kind={kind}
      data-testid={testId}
      role={isError ? "alert" : "status"}
      aria-live={isError ? "assertive" : "polite"}
    >
      <h2 className="empty-state__title">{title ?? copy.title}</h2>
      <div className="empty-state__description">
        {description ?? copy.description}
      </div>
      {action ? <div className="empty-state__action">{action}</div> : null}
    </section>
  );
}

function joinClassNames(...values: string[]) {
  return values.filter(Boolean).join(" ");
}
