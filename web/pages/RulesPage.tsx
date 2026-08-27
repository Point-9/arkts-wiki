import { AlertTriangle, RefreshCw, RotateCcw } from "lucide-react";

import {
  getCatalogExclusions,
  getCatalogReleases,
  getDedupClusters,
} from "../api/client";
import {
  isRecord,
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

export function RulesPage() {
  // Separate hooks start together on mount, so a failure in one catalog view
  // does not hide the other read-only evidence.
  const exclusionsRemote = useRemote(async () => {
    const payload = await getCatalogExclusions();
    return requireRecords(payload, "exclusions", "排除规则");
  });
  const clustersRemote = useRemote(async () => {
    const payload = await getDedupClusters();
    return requireRecords(payload, "clusters", "去重簇");
  });
  const releasesRemote = useRemote(async () => {
    const payload = await getCatalogReleases();
    const profiles = readRecord(payload, "profiles");
    if (!profiles) {
      throw new TypeError("GET /v1/catalog/releases 未返回有效的 profiles 对象");
    }
    return {
      releases: requireRecords(payload, "releases", "发布清单"),
      chunkingProfiles: requireRecords(profiles, "chunking", "切片配置版本"),
      analyzerProfiles: requireRecords(profiles, "analyzer", "分析器配置版本"),
    };
  });

  const reloadAll = () => {
    exclusionsRemote.reload();
    clustersRemote.reload();
    releasesRemote.reload();
  };
  const releases = releasesRemote.data?.releases ?? [];
  const activeReleaseStates = releases.map((release) => readBoolean(release, "is_active"));
  const hasKnownActiveRelease = activeReleaseStates.some((value) => value === true);
  const activeStateIsComplete = activeReleaseStates.every((value) => value !== undefined);
  const profileCount = releasesRemote.data
    ? releasesRemote.data.chunkingProfiles.length + releasesRemote.data.analyzerProfiles.length
    : undefined;
  const notices = [
    "本页只读取服务端冻结的规则、去重与发布记录，不会修改规则或重新构建索引。",
    "当前 HTTP 契约没有发布激活或回滚端点；回滚按钮保持禁用，页面不会伪造请求地址。",
  ];
  if (releasesRemote.data && activeStateIsComplete && !hasKnownActiveRelease) {
    notices.push("发布目录当前没有任何 is_active=true 的记录；这不是“最新构建已自动发布”。");
  } else if (releasesRemote.data && !activeStateIsComplete) {
    notices.push("至少一条发布记录未提供 is_active，当前激活发布无法完整判断。");
  }

  return (
    <div className="rules-page" data-testid="rules-page">
      <PageHeader
        eyebrow="Governance · immutable catalog"
        title="规则与发布"
        description="并行读取排除规则、去重簇、切片与分析器配置版本，以及发布闸门留下的事实。"
        actions={
          <button className="button secondary" type="button" onClick={reloadAll}>
            <RefreshCw size={14} aria-hidden="true" />
            全部重读
          </button>
        }
      />

      <NoticeStack notices={notices} testId="rules-contract-notices" />

      <div className="three-column rules-metrics" aria-label="治理目录摘要">
        <MetricCard
          label="排除规则"
          value={remoteCount(exclusionsRemote.loading, exclusionsRemote.error, exclusionsRemote.data?.length)}
          foot="exclusions[] 原始条目数"
        />
        <MetricCard
          label="去重簇"
          value={remoteCount(clustersRemote.loading, clustersRemote.error, clustersRemote.data?.length)}
          foot="clusters[] 原始条目数"
        />
        <MetricCard
          label="构建发布记录"
          value={remoteCount(releasesRemote.loading, releasesRemote.error, releasesRemote.data?.releases.length)}
          foot="存在记录不等于质量通过或已激活"
        />
        <MetricCard
          label="配置档案"
          value={remoteCount(releasesRemote.loading, releasesRemote.error, profileCount)}
          foot="chunking + analyzer 已登记版本"
        />
      </div>

      <Panel
        title="发布清单"
        description="构建记录、质量数据、可激活闸门和当前激活状态分别呈现，互不替代。"
        action={
          <button
            className="button secondary small"
            type="button"
            disabled
            aria-describedby="rollback-unavailable-reason"
            data-testid="rollback-disabled"
          >
            <RotateCcw size={13} aria-hidden="true" />
            回滚发布
          </button>
        }
      >
        <div className="panel-body rollback-unavailable" id="rollback-unavailable-reason">
          <div className="notice info">
            <AlertTriangle size={15} aria-hidden="true" />
            <div>
              <strong>回滚仅能在部署 CLI 执行</strong>
              <p>现有 21 个 HTTP 端点没有 release rollback 写接口，因此 Web 页面不会发送回滚请求。</p>
            </div>
          </div>
        </div>
        {releasesRemote.loading ? <Skeleton rows={6} /> : null}
        {releasesRemote.error ? (
          <div className="panel-body"><ErrorPanel error={releasesRemote.error} retry={releasesRemote.reload} /></div>
        ) : null}
        {!releasesRemote.loading && !releasesRemote.error && releases.length === 0 ? (
          <EmptyState
            kind="empty"
            title="发布清单为空"
            description="releases[] 没有记录；不能据此声称当前构建、质量门禁或回滚状态正常。"
          />
        ) : null}
        {!releasesRemote.loading && !releasesRemote.error && releases.length > 0 ? (
          <div className="release-catalog" data-testid="release-catalog">
            {releases.map((release, index) => (
              <ReleaseCard
                key={readString(release, "release_id") ?? `release-${index}`}
                release={release}
                index={index}
              />
            ))}
          </div>
        ) : null}
      </Panel>

      <Panel
        title="切片与 Analyzer 配置版本"
        description="仅展示数据库中登记的 profile；空数组不会用发布 manifest 的相似字段补齐。"
      >
        {releasesRemote.loading ? <Skeleton rows={5} /> : null}
        {releasesRemote.error ? (
          <div className="panel-body"><ErrorPanel error={releasesRemote.error} retry={releasesRemote.reload} /></div>
        ) : null}
        {releasesRemote.data ? (
          <div className="profile-groups">
            <ProfileTable kind="chunking" rows={releasesRemote.data.chunkingProfiles} />
            <ProfileTable kind="analyzer" rows={releasesRemote.data.analyzerProfiles} />
          </div>
        ) : null}
      </Panel>

      <Panel
        title="排除规则"
        description="规则的范围、理由、证据、状态与可恢复性均来自 catalog；页面不自行重判。"
      >
        {exclusionsRemote.loading ? <Skeleton rows={5} /> : null}
        {exclusionsRemote.error ? (
          <div className="panel-body"><ErrorPanel error={exclusionsRemote.error} retry={exclusionsRemote.reload} /></div>
        ) : null}
        {exclusionsRemote.data?.length === 0 ? (
          <EmptyState
            kind="empty"
            title="没有已登记的排除规则"
            description="exclusions[] 为空；这不表示所有内容都适合收录，只表示该目录当前没有规则记录。"
          />
        ) : null}
        {exclusionsRemote.data && exclusionsRemote.data.length > 0 ? (
          <ExclusionsTable rows={exclusionsRemote.data} />
        ) : null}
      </Panel>

      <Panel
        title="去重簇"
        description="主文档、成员数与相似度按服务端事实展示；前端不会重新选择主本。"
      >
        {clustersRemote.loading ? <Skeleton rows={6} /> : null}
        {clustersRemote.error ? (
          <div className="panel-body"><ErrorPanel error={clustersRemote.error} retry={clustersRemote.reload} /></div>
        ) : null}
        {clustersRemote.data?.length === 0 ? (
          <EmptyState
            kind="empty"
            title="没有去重簇记录"
            description="clusters[] 为空；页面不会把所有文档当成已完成去重。"
          />
        ) : null}
        {clustersRemote.data && clustersRemote.data.length > 0 ? (
          <div className="cluster-list" data-testid="cluster-list">
            {clustersRemote.data.map((cluster, index) => (
              <ClusterDisclosure
                key={readString(cluster, "cluster_id") ?? `cluster-${index}`}
                cluster={cluster}
              />
            ))}
          </div>
        ) : null}
      </Panel>
    </div>
  );
}

function ReleaseCard({ release, index }: { release: Record<string, unknown>; index: number }) {
  const releaseId = readNullableString(release, "release_id");
  const builtAt = readNullableString(release, "built_at");
  const qualityMetrics = readRecord(release, "quality_metrics");
  const validationPassed = readBoolean(release, "validation_passed");
  const isActive = readBoolean(release, "is_active");
  const rollbackReasonId = `release-rollback-${index}`;

  return (
    <article className="release-card" data-testid="release-card">
      <header className="release-card__header">
        <div>
          <p className="eyebrow">Index release</p>
          <h3 className="mono">{releaseId ?? "release_id 未提供"}</h3>
        </div>
        <StatusBadge
          kind={isActive === true ? "published" : isActive === false ? "archived" : "unknown"}
          label={isActive === true ? "当前激活" : isActive === false ? "未激活" : "激活状态未提供"}
        />
      </header>

      <div className="release-stage-grid" aria-label="发布状态分层">
        <section className="release-stage">
          <span className="release-stage__label">01 · 构建记录</span>
          <StatusBadge
            kind={builtAt ? "published" : "unknown"}
            label={builtAt ? "构建记录已生成" : "构建时间未提供"}
          />
          <TruthField label="构建时间" value={builtAt} nullText="未提供" />
          <TruthField
            label="Manifest 路径"
            value={readNullableString(release, "manifest_path")}
            nullText="未提供"
            className="mono"
          />
        </section>
        <section className="release-stage">
          <span className="release-stage__label">02 · 质量数据</span>
          <StatusBadge
            kind={qualityMetrics ? "candidate" : "unknown"}
            label={qualityMetrics ? "质量数据已记录" : "质量数据未提供"}
          />
          <p className="helper">“已记录”只说明存在 quality_metrics，不代表验证通过。</p>
          <TruthField
            label="知识摘要"
            value={readNullableString(release, "knowledge_digest")}
            nullText="未提供"
            className="mono"
          />
          <TruthField
            label="规则指纹"
            value={readNullableString(release, "rules_fingerprint")}
            nullText="未提供"
            className="mono"
          />
        </section>
        <section className="release-stage">
          <span className="release-stage__label">03 · 可激活闸门</span>
          <StatusBadge
            kind={validationPassed === true ? "published" : validationPassed === false ? "deprecated" : "unknown"}
            label={validationPassed === true ? "闸门通过，可激活" : validationPassed === false ? "闸门未通过，不可激活" : "闸门结果未提供"}
          />
          <p className="helper">此处只解释 validation_passed；未激活与未通过是不同事实。</p>
          <BlockingReasons release={release} validationPassed={validationPassed} />
        </section>
      </div>

      <footer className="release-card__footer">
        <div className="truth-grid">
          <TruthField
            label="父发布"
            value={readNullableString(release, "parent_release_id")}
            nullText="尚无父发布"
          />
          <TruthField
            label="激活时间"
            value={readNullableString(release, "activated_at")}
            nullText="未激活或未提供"
          />
          <TruthField
            label="回滚来源"
            value={readNullableString(release, "rolled_back_from")}
            nullText="没有记录"
          />
        </div>
        <button
          className="button secondary small"
          type="button"
          disabled
          aria-describedby={rollbackReasonId}
        >
          <RotateCcw size={12} aria-hidden="true" />
          回滚到此版本
        </button>
        <span className="helper" id={rollbackReasonId}>无 HTTP 回滚端点，按钮不会发出请求。</span>
      </footer>
    </article>
  );
}

function BlockingReasons({
  release,
  validationPassed,
}: {
  release: Record<string, unknown>;
  validationPassed: boolean | undefined;
}) {
  const raw = release.blocking_reasons;
  const reasons = readRecords(release, "blocking_reasons");
  if (!reasons) {
    return (
      <div className="notice danger" role="alert">
        <AlertTriangle size={14} aria-hidden="true" />
        <span>{raw === null ? "blocking_reasons 为 null，无法判断阻塞项。" : "blocking_reasons 缺失或格式无效。"}</span>
      </div>
    );
  }
  if (reasons.length === 0) {
    if (validationPassed === false) {
      return (
        <div className="notice danger" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>闸门未通过，但 blocking_reasons 为空；不能解释为“没有阻塞”。</span>
        </div>
      );
    }
    return <p className="success-text">blocking_reasons 为空数组（[]）。</p>;
  }
  return (
    <ul className="blocking-reasons" data-testid="blocking-reasons">
      {reasons.map((reason, index) => (
        <li key={`${readString(reason, "code") ?? "blocking"}-${index}`}>
          <strong className="mono">{readNullableString(reason, "code") ?? "阻塞代码未提供"}</strong>
          <span>{readNullableString(reason, "requirement") ?? "约束说明未提供"}</span>
          <small>受影响：{formatInteger(readNumber(reason, "count"))}</small>
        </li>
      ))}
    </ul>
  );
}

function ProfileTable({ kind, rows }: { kind: "chunking" | "analyzer"; rows: Record<string, unknown>[] }) {
  const chunking = kind === "chunking";
  return (
    <section className="profile-group" aria-label={chunking ? "切片配置版本" : "Analyzer 配置版本"}>
      <header className="profile-group__header">
        <div>
          <h3>{chunking ? "切片配置" : "Analyzer 配置"}</h3>
          <p>{chunking ? "边界、重叠与嵌入输入预算" : "分词器、词典、嵌入与重排模型"}</p>
        </div>
        <span className="tag">{formatInteger(rows.length)} 个版本</span>
      </header>
      {rows.length === 0 ? (
        <EmptyState
          kind="empty"
          title={chunking ? "未登记切片配置版本" : "未登记 Analyzer 配置版本"}
          description="接口明确返回空数组；页面保留该事实，不从其它文件补出一个版本。"
        />
      ) : (
        <div className="data-table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Profile</th>
                {chunking ? <><th>目标 / 边界</th><th>重叠 / 嵌入</th></> : <><th>分析器</th><th>模型</th></>}
                <th>登记时间</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={readString(row, "profile_version") ?? `${kind}-${index}`}>
                  <td className="mono">{readNullableString(row, "profile_version") ?? "未提供"}</td>
                  {chunking ? (
                    <>
                      <td>目标 {formatInteger(readNumber(row, "target_chars"))} · 最大 {formatInteger(readNumber(row, "hard_max_chars"))} · 最小 {formatInteger(readNumber(row, "min_chars"))}</td>
                      <td>重叠 {formatInteger(readNumber(row, "overlap_chars"))} · embed {formatInteger(readNumber(row, "embed_max_chars"))}</td>
                    </>
                  ) : (
                    <>
                      <td>{readNullableString(row, "tokenizer") ?? "tokenizer 未提供"}<br /><span className="muted">词典 {readNullableString(row, "dictionary_version") ?? "未提供"}</span></td>
                      <td>{readNullableString(row, "embedding_model") ?? "embedding 未提供"}<br /><span className="muted">重排 {readNullableString(row, "rerank_model") ?? "未提供"}</span></td>
                    </>
                  )}
                  <td>{readNullableString(row, "created_at") ?? "未提供"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function ExclusionsTable({ rows }: { rows: Record<string, unknown>[] }) {
  return (
    <div className="data-table-wrap" data-testid="exclusions-table">
      <table className="data-table">
        <thead><tr><th>范围</th><th>规则与理由</th><th>状态</th><th>证据与追踪</th></tr></thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={readString(row, "exclusion_id") ?? `exclusion-${index}`}>
              <td>
                <strong>{readNullableString(row, "scope") ?? "scope 未提供"}</strong>
                <div className="mono">{readNullableString(row, "repo_path") ?? "repo_path 未提供"}</div>
                <div className="mono muted">{readNullableString(row, "relative_path") ?? "relative_path 未提供"}</div>
              </td>
              <td>
                <code>{readNullableString(row, "rule") ?? "rule 未提供"}</code>
                <p>{readNullableString(row, "reason") ?? "reason 未提供"}</p>
              </td>
              <td>
                <span className="tag">{readNullableString(row, "status") ?? "状态未提供"}</span>
                <TruthField label="可恢复" value={readBooleanish(row, "restorable")} nullText="未提供" />
                <TruthField label="生效时间" value={readNullableString(row, "effective_at")} nullText="未提供" />
              </td>
              <td>
                <TruthField label="创建者" value={readNullableString(row, "created_by")} nullText="未提供" />
                <details className="disclosure">
                  <summary>查看证据原文</summary>
                  <pre className="mono">{formatJson(row.evidence)}</pre>
                </details>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ClusterDisclosure({ cluster }: { cluster: Record<string, unknown> }) {
  const membersRaw = cluster.members;
  const members = readRecords(cluster, "members");
  const clusterId = readNullableString(cluster, "cluster_id");
  return (
    <details className="disclosure cluster-disclosure">
      <summary>
        <span className="mono">{clusterId ?? "cluster_id 未提供"}</span>
        <span className="tag">{readNullableString(cluster, "kind") ?? "kind 未提供"}</span>
        <span className="muted">声明成员 {formatInteger(readNumber(cluster, "member_count"))}</span>
      </summary>
      <div className="cluster-detail">
        <div className="truth-grid">
          <TruthField label="主文档" value={readNullableString(cluster, "primary_document_id")} nullText="未提供" className="mono" />
          <TruthField label="规范化哈希" value={readNullableString(cluster, "normalized_hash")} nullText="未提供" className="mono" />
          <TruthField label="判定时间" value={readNullableString(cluster, "decided_at")} nullText="未提供" />
          <TruthField label="返回成员数" value={members ? members.length : null} nullText="成员字段缺失或格式无效" />
        </div>
        {!members ? (
          <div className="notice danger" role="alert">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{membersRaw === null ? "members 为 null，无法核对簇成员。" : "members 缺失或格式无效，无法核对簇成员。"}</span>
          </div>
        ) : members.length === 0 ? (
          <p className="muted">members 明确为空数组（[]）；不会用 member_count 生成虚构成员。</p>
        ) : (
          <div className="data-table-wrap">
            <table className="data-table">
              <thead><tr><th>文档</th><th>标题 / 语言</th><th>主本</th><th>相似度</th></tr></thead>
              <tbody>
                {members.map((member, index) => (
                  <tr key={readString(member, "document_id") ?? `member-${index}`}>
                    <td className="mono">{readNullableString(member, "document_id") ?? "未提供"}</td>
                    <td>{readNullableString(member, "title") ?? "标题未提供"}<br /><span className="muted">{readNullableString(member, "language") ?? "语言未提供"}</span></td>
                    <td>{formatBooleanish(member, "is_primary")}</td>
                    <td>{formatDecimal(readNumber(member, "similarity"))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </details>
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

function requireRecords(record: Record<string, unknown>, key: string, label: string) {
  const rows = readRecords(record, key);
  if (!rows) throw new TypeError(`${label}字段 ${key} 缺失或不是对象数组`);
  return rows;
}

function remoteCount(loading: boolean, error: Error | null, value: number | undefined) {
  if (loading) return "读取中";
  if (error) return "读取失败";
  return formatInteger(value);
}

function formatInteger(value: number | undefined) {
  return value === undefined ? "未提供" : INTEGER.format(value);
}

function formatDecimal(value: number | undefined) {
  return value === undefined ? "未提供" : value.toLocaleString("zh-CN", { maximumFractionDigits: 6 });
}

function readBooleanish(record: Record<string, unknown>, key: string) {
  const boolean = readBoolean(record, key);
  if (boolean !== undefined) return boolean;
  const number = readNumber(record, key);
  if (number === 1) return true;
  if (number === 0) return false;
  return undefined;
}

function formatBooleanish(record: Record<string, unknown>, key: string) {
  const value = readBooleanish(record, key);
  return value === true ? "是" : value === false ? "否" : "未提供";
}

function formatJson(value: unknown) {
  if (value === undefined) return "字段未提供";
  if (value === null) return "null";
  if (!isRecord(value) && !Array.isArray(value)) return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "值无法序列化";
  }
}
