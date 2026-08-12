import { useId } from "react";

export interface DegradationNotice {
  code?: string;
  requested_capability: string;
  applied_capability: string | null;
  impact: string;
}

export interface NoticeStackProps {
  gapNotices?: readonly string[] | null;
  degradationNotices?: readonly DegradationNotice[] | null;
  /** AI or other user-facing notices that are neither gaps nor degradations. */
  notices?: readonly string[] | null;
  className?: string;
  testId?: string;
}

/** Shows every non-empty contract notice in a dedicated, accessible region. */
export function NoticeStack({
  gapNotices,
  degradationNotices,
  notices,
  className = "",
  testId = "notice-stack",
}: NoticeStackProps) {
  const idPrefix = useId();
  const gaps = gapNotices ?? [];
  const degradations = degradationNotices ?? [];
  const generalNotices = notices ?? [];

  if (gaps.length === 0 && degradations.length === 0 && generalNotices.length === 0) {
    return null;
  }

  return (
    <section
      className={joinClassNames("notice-stack", className)}
      data-testid={testId}
      aria-label="系统提示"
      aria-live="polite"
      role="region"
    >
      {gaps.length > 0 ? (
        <section
          className="notice-stack__group notice-stack__group--gap"
          data-kind="gap"
          data-testid="gap-notices"
          aria-labelledby={`${idPrefix}-gap-title`}
        >
          <h2 id={`${idPrefix}-gap-title`} className="notice-stack__title">
            已知知识缺口
          </h2>
          <ul className="notice-stack__list">
            {gaps.map((notice, index) => (
              <li
                className="notice notice--gap"
                data-kind="gap"
                data-testid="gap-notice"
                key={`gap-${index}-${notice}`}
              >
                {visibleText(notice)}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {degradations.length > 0 ? (
        <section
          className="notice-stack__group notice-stack__group--degradation"
          data-kind="degradation"
          data-testid="degradation-notices"
          aria-labelledby={`${idPrefix}-degradation-title`}
        >
          <h2 id={`${idPrefix}-degradation-title`} className="notice-stack__title">
            检索能力已降级
          </h2>
          <ul className="notice-stack__list">
            {degradations.map((notice, index) => (
              <li
                className="notice notice--degradation"
                data-kind="degradation"
                data-testid="degradation-notice"
                key={`${notice.code ?? "degradation"}-${index}`}
              >
                <p className="notice__impact">{visibleText(notice.impact)}</p>
                <dl className="notice__details">
                  <div>
                    <dt>请求能力</dt>
                    <dd>{visibleText(notice.requested_capability)}</dd>
                  </div>
                  <div>
                    <dt>实际应用</dt>
                    <dd>
                      {notice.applied_capability == null ||
                      notice.applied_capability.trim() === ""
                        ? "未应用替代能力"
                        : notice.applied_capability}
                    </dd>
                  </div>
                  {notice.code ? (
                    <div>
                      <dt>提示代码</dt>
                      <dd>{notice.code}</dd>
                    </div>
                  ) : null}
                </dl>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {generalNotices.length > 0 ? (
        <section
          className="notice-stack__group notice-stack__group--general"
          data-kind="notice"
          data-testid="general-notices"
          aria-labelledby={`${idPrefix}-general-title`}
        >
          <h2 id={`${idPrefix}-general-title`} className="notice-stack__title">
            重要提示
          </h2>
          <ul className="notice-stack__list">
            {generalNotices.map((notice, index) => (
              <li
                className="notice notice--general"
                data-kind="notice"
                data-testid="general-notice"
                key={`notice-${index}-${notice}`}
              >
                {visibleText(notice)}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </section>
  );
}

function visibleText(value: string) {
  return value.trim() === "" ? "提示内容尚未提供" : value;
}

function joinClassNames(...values: string[]) {
  return values.filter(Boolean).join(" ");
}
