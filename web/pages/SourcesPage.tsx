import { GitCommit, RefreshCw, ShieldCheck } from "lucide-react";

import { getCatalogSources } from "../api/client";
import {
  readArray,
  readBoolean,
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

export function SourcesPage() {
  const remote = useRemote(async () => {
    const payload = await getCatalogSources();
    const sources = readRecords(payload, "sources");
    if (!sources) {
      throw new TypeError("GET /v1/catalog/sources 未返回有效的 sources[]");
    }
    return sources;
  });

  const sources = remote.data ?? [];
  const documentCounts = sources.map((source) => readNumber(source, "document_count"));
  const canSumDocuments = documentCounts.every(
    (value): value is number => value !== undefined,
  );
  const documentTotal = canSumDocuments
    ? documentCounts.reduce((total, value) => total + value, 0)
    : undefined;
  const snapshots = sources.filter((source) => readRecord(source, "snapshot")).length;
  const registeredRemotes = sources.filter(
    (source) => readBoolean(source, "remote_registered") === true,
  ).length;
  const unknownRemoteStates = sources.filter(
    (source) => readBoolean(source, "remote_registered") === undefined,
  ).length;

  return (
    <div className="sources-page" data-testid="sources-page">
      <PageHeader
        eyebrow="Catalog · frozen evidence"
        title="冻结来源"
        description="查看摄取时登记的来源、固定提交与基线时间。本页是只读证据目录，不代表上游仓库的实时状态。"
        actions={
          <button className="button secondary" type="button" onClick={remote.reload}>
            <RefreshCw size={14} aria-hidden="true" />
            重新读取
          </button>
        }
      />

      <NoticeStack
        notices={[
          "这是固定基线，不是实时来源监控。页面不会发起同步，也不会把历史检查时间解释为当前在线状态。",
          "来源响应没有提供“是否纳入当前发布”的逐来源事实；页面不会根据文档数、快照或远程地址自行推断。",
        ]}
        testId="sources-baseline-notices"
      />

      <div className="three-column catalog-metrics" aria-label="来源目录摘要">
        <MetricCard
          label="来源记录"
          value={remote.loading ? "读取中" : remote.error ? "读取失败" : formatInteger(sources.length)}
          foot="接口返回的冻结来源条目数"
        />
        <MetricCard
          label="已登记固定快照"
          value={remote.loading ? "读取中" : remote.error ? "读取失败" : `${formatInteger(snapshots)} / ${formatInteger(sources.length)}`}
          foot="只表示 snapshot 字段存在"
        />
        <MetricCard
          label="文档记录合计"
          value={remote.loading ? "读取中" : remote.error ? "读取失败" : formatInteger(documentTotal)}
          foot={documentTotal === undefined && !remote.loading && !remote.error
            ? "至少一个来源未提供 document_count，未强行按 0 汇总"
            : "各来源 document_count 的可验证合计"}
        />
      </div>

      <Panel
        title="来源与固定证据"
        description="保留空值与未知状态；许可未登记不会被显示成已批准。"
        action={
          <span className="tag">
            <ShieldCheck size={12} aria-hidden="true" />
            只读目录
          </span>
        }
      >
        {remote.loading ? <Skeleton rows={7} /> : null}
        {remote.error ? <div className="panel-body"><ErrorPanel error={remote.error} retry={remote.reload} /></div> : null}
        {!remote.loading && !remote.error && sources.length === 0 ? (
          <EmptyState
            kind="empty"
            title="目录返回空来源列表"
            description="这只表示 sources[] 当前为空；不等于来源均已同步、通过许可审批或进入发布。"
          />
        ) : null}
        {!remote.loading && !remote.error && sources.length > 0 ? (
          <div className="source-list" data-testid="source-list">
            {sources.map((source, index) => (
              <SourceCard
                key={readString(source, "repo_path") ?? `source-${index}`}
                source={source}
              />
            ))}
          </div>
        ) : null}
      </Panel>

      {!remote.loading && !remote.error ? (
        <Panel
          className="panel-subtle source-integrity-panel"
          title="映射完整性"
          description="这些数值描述目录字段是否存在，不是网络连通性检查。"
        >
          <div className="panel-body truth-grid">
            <TruthField
              label="远程地址已登记"
              value={`${formatInteger(registeredRemotes)} / ${formatInteger(sources.length)}`}
            />
            <TruthField
              label="远程登记状态未提供"
              value={unknownRemoteStates}
              nullText="0"
            />
            <TruthField
              label="实时同步状态"
              value={null}
              nullText="MVP 接口未提供，不能判定"
            />
          </div>
        </Panel>
      ) : null}
    </div>
  );
}

function SourceCard({ source }: { source: Record<string, unknown> }) {
  const snapshot = readRecord(source, "snapshot");
  const repoPath = readNullableString(source, "repo_path");
  const remoteRegistered = readBoolean(source, "remote_registered");
  const allowedRefs = readArray(source, "allowed_refs");
  const snapshotState = snapshot
    ? "固定快照已登记"
    : source.snapshot === null
      ? "尚未登记固定快照"
      : "快照字段未提供";

  return (
    <article className="source-card" data-testid="source-card">
      <header className="source-card__header">
        <div>
          <p className="eyebrow">Frozen source</p>
          <h3 className="mono">{repoPath ?? "来源路径未提供"}</h3>
          <div className="tag-row">
            <span className="tag">{readNullableString(source, "platform") ?? "平台未提供"}</span>
            <span className="tag">{readNullableString(source, "source_type") ?? "来源类型未提供"}</span>
            <span className="tag">等级 {readNullableString(source, "authority_level") ?? "未提供"}</span>
          </div>
        </div>
        <StatusBadge
          kind={snapshot ? "published" : "unknown"}
          label={snapshotState}
          ariaLabel={`固定快照：${snapshotState}`}
        />
      </header>

      <div className="source-card__body">
        <section className="source-card__evidence" aria-label="固定证据">
          <div className="source-card__section-title">
            <GitCommit size={15} aria-hidden="true" />
            <strong>固定证据</strong>
          </div>
          <div className="truth-grid">
            <TruthField
              label="Snapshot ID"
              value={snapshot ? readNullableString(snapshot, "snapshot_id") : null}
              nullText={snapshot ? "尚未提供" : snapshotState}
            />
            <TruthField
              label="固定 commit"
              value={snapshot ? readNullableString(snapshot, "source_commit") : null}
              nullText={snapshot ? "尚未提供" : snapshotState}
              className="mono"
            />
            <TruthField
              label="Commit 时间"
              value={snapshot ? readNullableString(snapshot, "source_commit_committed_at") : null}
              nullText="尚未提供"
            />
            <TruthField
              label="基线抓取时间"
              value={snapshot ? readNullableString(snapshot, "fetched_at") : null}
              nullText="尚未提供"
            />
            <TruthField
              label="摄取规则版本"
              value={snapshot ? readNullableString(snapshot, "ingest_rules_version") : null}
              nullText="尚未提供"
            />
            <TruthField
              label="规则指纹"
              value={snapshot ? readNullableString(snapshot, "rules_fingerprint") : null}
              nullText="尚未提供"
              className="mono"
            />
          </div>
        </section>

        <section className="source-card__governance" aria-label="来源治理事实">
          <div className="truth-grid">
            <TruthField
              label="许可状态"
              value={readNullableString(source, "license_status")}
              variant="approval"
            />
            <TruthField
              label="SPDX"
              value={readNullableString(source, "license_spdx")}
              nullText="尚未登记"
            />
            <TruthField
              label="远程地址登记"
              value={remoteRegistered === undefined ? null : remoteRegistered ? "已登记" : "未登记"}
              nullText="状态未提供"
            />
            <TruthField
              label="远程地址"
              value={readNullableString(source, "remote")}
              nullText="尚未登记"
              className="mono"
            />
            <TruthField
              label="允许 refs"
              value={formatUnknownList(allowedRefs, source.allowed_refs)}
              nullText="字段未提供"
            />
            <TruthField
              label="文档记录数"
              value={formatInteger(readNumber(source, "document_count"))}
              nullText="未提供，不能按 0 处理"
            />
            <TruthField
              label="目录中的同步状态"
              value={readNullableString(source, "sync_state")}
              nullText="尚未提供"
            />
            <TruthField
              label="最后检查时间（记录值）"
              value={readNullableString(source, "last_checked_at")}
              nullText="尚未提供"
            />
            <TruthField
              label="纳入当前发布"
              value={null}
              nullText="来源接口未提供，无法判断"
            />
          </div>
        </section>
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

function formatInteger(value: number | undefined) {
  return value === undefined ? "未提供" : INTEGER.format(value);
}

function formatUnknownList(values: unknown[] | undefined, raw: unknown) {
  if (values) {
    if (values.length === 0) return "空列表（[]）";
    return values.map(formatScalar).join("、");
  }
  if (raw === null) return "null（尚未登记）";
  return undefined;
}

function formatScalar(value: unknown) {
  if (value === null) return "null";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return "无法序列化的值";
  }
}
