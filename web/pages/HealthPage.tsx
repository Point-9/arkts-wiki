import { AlertTriangle, RefreshCw } from "lucide-react";

import { getCatalogGaps, getCatalogHealth } from "../api/client";
import {
  readNullableString,
  readNumber,
  readRecord,
  readRecords,
  readString,
} from "../api/records";
import { EmptyState } from "../components/EmptyState";
import { NoticeStack } from "../components/NoticeStack";
import { ErrorPanel, PageHeader, Panel, Skeleton } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";
import { useRemote } from "../hooks/useRemote";

const INTEGER = new Intl.NumberFormat("zh-CN");

const DISTRIBUTION_LABELS: Record<string, string> = {
  resolved: "已解析",
  missing: "缺失",
  pending_admin: "等待管理员补录",
  not_applicable: "不适用",
  approved: "已批准",
  pending: "待审批",
  denied: "已拒绝",
  unregistered: "尚未登记",
  unreviewed: "尚未审核",
  in_review: "审核中",
  rejected: "已退回",
};

export function HealthPage() {
  // Both resources start on the same render. They remain independent so a
  // health failure can never be disguised by an empty gaps response, or vice versa.
  const gapsRemote = useRemote(async () => {
    const payload = await getCatalogGaps();
    const gaps = readRecords(payload, "gaps");
    if (!gaps) throw new TypeError("GET /v1/catalog/gaps 未返回有效的 gaps[]");
    return gaps;
  });
  const healthRemote = useRemote(async () => getCatalogHealth());

  const reloadAll = () => {
    gapsRemote.reload();
    healthRemote.reload();
  };
  const gaps = gapsRemote.data ?? [];
  const openGaps = gaps.filter((gap) => readString(gap, "status") === "open");
  const unknownGapStatuses = gaps.filter((gap) => !readString(gap, "status")).length;
  const visibleGapNotices = openGaps
    .map((gap) => readString(gap, "user_facing_note"))
    .filter((value): value is string => value !== undefined && value.trim() !== "");
  const contractNotices = [
    "健康端点只提供语料数量和字段状态分布，不包含备份可恢复性、磁盘容量、进程存活或告警系统状态。未提供的维度不能显示为正常。",
    "分布字段为 null、空对象、缺失或含非数字值时，页面会标记“无法判断”，不会把它们合并为 0。",
  ];
  if (gapsRemote.error) {
    contractNotices.push("来源缺口接口读取失败；当前不能声称“没有开放缺口”。");
  }
  if (healthRemote.error) {
    contractNotices.push("语料健康摘要读取失败；当前不能展示健康或就绪结论。");
  }

  return (
    <div className="health-page" data-testid="health-page">
      <PageHeader
        eyebrow="Corpus health · known gaps"
        title="缺口与告警"
        description="把已登记知识缺口、语料计数与治理字段分布放在同一视图中；未知就是未知，不用绿色状态掩盖。"
        actions={
          <button className="button secondary" type="button" onClick={reloadAll}>
            <RefreshCw size={14} aria-hidden="true" />
            全部重读
          </button>
        }
      />

      <NoticeStack
        gapNotices={visibleGapNotices}
        notices={contractNotices}
        testId="health-notices"
      />

      <div className="three-column health-metrics" aria-label="语料健康摘要">
        <MetricCard
          label="文档"
          value={healthMetric(healthRemote.loading, healthRemote.error, healthRemote.data, "documents")}
          foot="documents 表记录数"
        />
        <MetricCard
          label="切片"
          value={healthMetric(healthRemote.loading, healthRemote.error, healthRemote.data, "chunks")}
          foot="chunks 表记录数"
        />
        <MetricCard
          label="符号"
          value={healthMetric(healthRemote.loading, healthRemote.error, healthRemote.data, "symbols")}
          foot="symbols 表记录数"
        />
        <MetricCard
          label="开放缺口"
          value={gapsRemote.loading ? "读取中" : gapsRemote.error ? "读取失败" : formatInteger(openGaps.length)}
          foot={unknownGapStatuses > 0
            ? `${formatInteger(unknownGapStatuses)} 条缺口状态未提供，未计入开放数`
            : "只统计 status=open 的已登记条目"}
        />
      </div>

      <Panel
        title="可判定范围"
        description="该结论只覆盖接口实际返回的三组治理分布，不等于系统整体健康。"
      >
        {healthRemote.loading ? <Skeleton rows={4} /> : null}
        {healthRemote.error ? (
          <div className="panel-body"><ErrorPanel error={healthRemote.error} retry={healthRemote.reload} /></div>
        ) : null}
        {healthRemote.data ? <HealthAssessment health={healthRemote.data} openGapCount={openGaps.length} gapsKnown={!gapsRemote.error && !gapsRemote.loading} /> : null}
      </Panel>

      <Panel
        title="治理字段分布"
        description="逐项保留服务端键名和计数；分布为空不会被解释为“全部合规”。"
      >
        {healthRemote.loading ? <Skeleton rows={7} /> : null}
        {healthRemote.error ? (
          <div className="panel-body"><ErrorPanel error={healthRemote.error} retry={healthRemote.reload} /></div>
        ) : null}
        {healthRemote.data ? (
          <div className="health-distributions">
            <DistributionCard
              health={healthRemote.data}
              field="upstream_url_status"
              title="来源链接状态"
              description="外部定位事实；missing/pending 不能隐藏。"
            />
            <DistributionCard
              health={healthRemote.data}
              field="license_status"
              title="许可状态"
              description="unregistered 与 null 不是 approved。"
            />
            <DistributionCard
              health={healthRemote.data}
              field="review_status"
              title="审核状态"
              description="未审核不会自动视作审核通过。"
            />
          </div>
        ) : null}
      </Panel>

      <Panel
        title="来源缺口"
        description="展示 impact、用户可见提示和补齐计划；关闭状态也保留历史。"
      >
        {gapsRemote.loading ? <Skeleton rows={6} /> : null}
        {gapsRemote.error ? (
          <div className="panel-body"><ErrorPanel error={gapsRemote.error} retry={gapsRemote.reload} /></div>
        ) : null}
        {gapsRemote.data?.length === 0 ? (
          <EmptyState
            kind="empty"
            title="source_gaps 返回空数组"
            description="这只表示当前没有已登记缺口，不代表监控、备份、磁盘或语料完整性健康。"
          />
        ) : null}
        {gapsRemote.data && gapsRemote.data.length > 0 ? (
          <div className="gap-list" data-testid="gap-list">
            {gapsRemote.data.map((gap, index) => (
              <GapCard key={readString(gap, "gap_id") ?? `gap-${index}`} gap={gap} />
            ))}
          </div>
        ) : null}
      </Panel>

      <Panel
        className="panel-subtle unavailable-health-dimensions"
        title="尚无接口事实的运行维度"
        description="不显示占位绿灯，避免把“没有数据”误读为“没有问题”。"
      >
        <div className="panel-body truth-grid">
          <TruthField label="备份验证" value={null} nullText="接口未提供，无法判断" />
          <TruthField label="磁盘容量" value={null} nullText="接口未提供，无法判断" />
          <TruthField label="服务进程存活" value={null} nullText="接口未提供，无法判断" />
          <TruthField label="外部模型可用性" value={null} nullText="接口未提供，无法判断" />
        </div>
      </Panel>
    </div>
  );
}

function HealthAssessment({
  health,
  openGapCount,
  gapsKnown,
}: {
  health: Record<string, unknown>;
  openGapCount: number;
  gapsKnown: boolean;
}) {
  const assessment = assessHealth(health);
  const unknown = assessment.unknownReasons.length > 0 || !gapsKnown;
  const blocked = assessment.blockingCount > 0 || (gapsKnown && openGapCount > 0);
  const frozenAdvisory = !blocked && !unknown && assessment.advisoryCount > 0;
  const frozenDocuments = readNumber(health, "frozen_documents");

  return (
    <div className="panel-body health-assessment" data-state={blocked ? "blocked" : unknown ? "unknown" : frozenAdvisory ? "frozen-advisory" : "observed-clear"}>
      <div className={`notice ${blocked ? "danger" : "info"}`} role={blocked || unknown ? "alert" : "status"}>
        <AlertTriangle size={17} aria-hidden="true" />
        <div>
          <strong>
            {blocked
              ? "已观察到发布或完整性阻塞"
              : unknown
                ? "现有数据不足以判定"
                : frozenAdvisory
                  ? "冻结语料的历史治理状态已单独标注"
                : "已返回的三组分布未观察到阻塞值"}
          </strong>
          <p>
            {blocked
              ? `${assessment.blockingCount > 0 ? `治理分布中至少有 ${formatInteger(assessment.blockingCount)} 条阻塞记录` : "治理分布未观察到阻塞记录"}${gapsKnown ? `；开放缺口 ${formatInteger(openGapCount)} 个` : "；缺口列表读取状态未知"}。`
              : unknown
                ? "至少一个必要分布缺失、为空或格式无效；未知值不会按 0 处理。"
                : frozenAdvisory
                  ? `冻结语料中共有 ${formatInteger(assessment.advisoryCount)} 项“许可未登记/尚未审核”字段记录；这是 ${formatInteger(frozenDocuments)} 篇冻结文档在两个维度上的状态合计，不是文档数，也不作为当前活动 release 的发布阻塞。`
                : "该结论不覆盖备份、磁盘、进程或模型服务，不能简写为“系统健康”。"}
          </p>
        </div>
      </div>
      {assessment.unknownReasons.length > 0 ? (
        <ul className="health-unknown-reasons">
          {assessment.unknownReasons.map((reason) => <li key={reason}>{reason}</li>)}
        </ul>
      ) : null}
    </div>
  );
}

function DistributionCard({
  health,
  field,
  title,
  description,
}: {
  health: Record<string, unknown>;
  field: string;
  title: string;
  description: string;
}) {
  const raw = health[field];
  const distribution = readRecord(health, field);
  const entries = distribution ? Object.entries(distribution) : [];
  const numericEntries = entries.filter((entry): entry is [string, number] => (
    typeof entry[1] === "number" && Number.isFinite(entry[1])
  ));
  const complete = distribution !== undefined && entries.length > 0 && numericEntries.length === entries.length;
  const total = complete
    ? numericEntries.reduce((sum, [, count]) => sum + count, 0)
    : undefined;

  return (
    <section className="distribution-card" data-field={field}>
      <header>
        <div><h3>{title}</h3><p>{description}</p></div>
        <span className="tag">合计 {formatInteger(total)}</span>
      </header>
      {!distribution ? (
        <div className="notice danger" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>{raw === null ? `${field} 为 null，无法判断。` : `${field} 缺失或不是对象，无法判断。`}</span>
        </div>
      ) : entries.length === 0 ? (
        <div className="notice" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>{field} 明确返回空对象；空分布不等于全部计数为 0。</span>
        </div>
      ) : (
        <div className="data-table-wrap">
          <table className="data-table">
            <thead><tr><th>服务端状态</th><th>记录数</th></tr></thead>
            <tbody>
              {entries.map(([status, count]) => (
                <tr key={status}>
                  <td><span className="tag">{DISTRIBUTION_LABELS[status] ?? "未识别状态"}</span><span className="mono muted"> {status}</span></td>
                  <td className={typeof count === "number" && Number.isFinite(count) ? "" : "danger-text"}>
                    {typeof count === "number" && Number.isFinite(count) ? formatInteger(count) : `非数字值：${safeScalar(count)}`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function GapCard({ gap }: { gap: Record<string, unknown> }) {
  const status = readNullableString(gap, "status");
  const statusKind = status === "open" ? "pending-review" : status === "closed" ? "archived" : "unknown";
  const statusLabel = status === "open" ? "开放（open）" : status === "closed" ? "已关闭（closed）" : status ? `未知状态（${status}）` : "状态未提供";
  return (
    <article className="gap-card" data-testid="gap-card">
      <header className="gap-card__header">
        <div>
          <p className="eyebrow">Source gap</p>
          <h3>{readNullableString(gap, "title") ?? "缺口标题未提供"}</h3>
          <span className="mono muted">{readNullableString(gap, "gap_id") ?? "gap_id 未提供"}</span>
        </div>
        <StatusBadge kind={statusKind} label={statusLabel} />
      </header>
      <div className="gap-card__body truth-grid">
        <TruthField label="影响范围" value={readNullableString(gap, "impact_scope")} nullText="尚未提供" />
        <TruthField label="面向用户的提示" value={readNullableString(gap, "user_facing_note")} nullText="尚未提供，不能隐藏该缺口" />
        <TruthField label="补齐计划" value={readNullableString(gap, "plan")} nullText="尚未提供" />
        <TruthField label="登记时间" value={readNullableString(gap, "opened_at")} nullText="尚未提供" />
        <TruthField label="关闭时间" value={readNullableString(gap, "closed_at")} nullText={status === "open" ? "仍开放" : "尚未提供"} />
      </div>
    </article>
  );
}

function MetricCard({ label, value, foot }: { label: string; value: string; foot: string }) {
  return (
    <div className="metric-card">
      <span className="metric-card-label">{label}</span>
      <strong className="metric-card-value">{value}</strong>
      <span className="metric-card-foot">{foot}</span>
    </div>
  );
}

function healthMetric(
  loading: boolean,
  error: Error | null,
  health: Record<string, unknown> | null,
  key: string,
) {
  if (loading) return "读取中";
  if (error) return "读取失败";
  if (!health) return "未提供";
  return formatInteger(readNumber(health, key));
}

function assessHealth(health: Record<string, unknown>) {
  const frozen = readString(health, "corpus_mode") === "frozen";
  const definitions = [
    { field: "upstream_url_status", healthy: new Set(["resolved", "not_applicable"]), advisory: new Set<string>() },
    { field: "license_status", healthy: new Set(["approved", "not_applicable"]), advisory: frozen ? new Set(["unregistered"]) : new Set<string>() },
    { field: "review_status", healthy: new Set(["approved"]), advisory: frozen ? new Set(["unreviewed"]) : new Set<string>() },
  ];
  let blockingCount = 0;
  let advisoryCount = 0;
  const unknownReasons: string[] = [];
  for (const definition of definitions) {
    const distribution = readRecord(health, definition.field);
    if (!distribution) {
      unknownReasons.push(`${definition.field} 缺失、为 null 或格式无效`);
      continue;
    }
    const entries = Object.entries(distribution);
    if (entries.length === 0) {
      unknownReasons.push(`${definition.field} 是空对象`);
      continue;
    }
    for (const [status, count] of entries) {
      if (typeof count !== "number" || !Number.isFinite(count) || count < 0) {
        unknownReasons.push(`${definition.field}.${status} 不是有效非负计数`);
        continue;
      }
      if (definition.healthy.has(status)) continue;
      if (definition.advisory.has(status)) advisoryCount += count;
      else blockingCount += count;
    }
  }
  return { blockingCount, advisoryCount, unknownReasons };
}

function formatInteger(value: number | undefined) {
  return value === undefined ? "未提供" : INTEGER.format(value);
}

function safeScalar(value: unknown) {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return "无法序列化";
  }
}
