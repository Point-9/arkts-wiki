import { AlertTriangle, Archive, CheckCircle2, History, RotateCcw, SendToBack, ShieldAlert, Undo2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import {
  actOnManualDocument,
  describeApiError,
  getAudit,
  getManualDocument,
  getPublishJob,
  getReviewQueue,
  retryPublishJob,
  type ManualAction,
  type ManualDetail,
  type ManualQueueItem,
  type PublicationJob,
} from "../api/client";
import { isRecord, readRecords, readString } from "../api/records";
import { useAuth } from "../auth/AuthProvider";
import { EmptyState } from "../components/EmptyState";
import { MarkdownContent } from "../components/MarkdownContent";
import { PageHeader, Panel, Skeleton } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";

const actions = [
  { id: "publish", label: "批准并发布", icon: CheckCircle2, tone: "primary" },
  { id: "reject", label: "退回修改", icon: Undo2, tone: "danger" },
  { id: "withdraw", label: "撤回", icon: SendToBack, tone: "secondary" },
  { id: "deprecate", label: "标记废弃", icon: ShieldAlert, tone: "secondary" },
  { id: "archive", label: "归档", icon: Archive, tone: "secondary" },
  { id: "restore", label: "恢复发布", icon: RotateCcw, tone: "secondary" },
] as const satisfies ReadonlyArray<{ id: ManualAction; label: string; icon: typeof CheckCircle2; tone: string }>;

const TERMINAL_JOB_STATES = new Set(["active", "failed", "blocked"]);
const ACTION_CAPABILITY: Record<ManualAction, string> = {
  publish: "manual:publish",
  reject: "manual:review",
  withdraw: "manual:lifecycle",
  deprecate: "manual:lifecycle",
  archive: "manual:lifecycle",
  restore: "manual:lifecycle",
  submit: "manual:submit",
};

export function ReviewPage() {
  const auth = useAuth();
  const [status, setStatus] = useState("");
  const [queue, setQueue] = useState<ManualQueueItem[]>([]);
  const [selected, setSelected] = useState<ManualQueueItem | null>(null);
  const [document, setDocument] = useState<ManualDetail | null>(null);
  const [audit, setAudit] = useState<Record<string, unknown>[]>([]);
  const [job, setJob] = useState<PublicationJob | null>(null);
  const [reason, setReason] = useState("");
  const [authorizationBasis, setAuthorizationBasis] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const selectionRequest = useRef(0);
  const queueRequest = useRef(0);

  const load = async (nextStatus = status) => {
    const requestId = ++queueRequest.current;
    setLoading(true);
    setError(null);
    try {
      const raw = await getReviewQueue(nextStatus || null, 100);
      if (requestId !== queueRequest.current) return;
      const items = raw.documents.filter((item) => item.repo_path.startsWith("manual/"));
      setQueue(items);
      setSelected((current) => current
        ? items.find((item) => item.manual_document_id === current.manual_document_id) || current
        : null);
    } catch (reasonValue) {
      if (requestId === queueRequest.current) setError(describeApiError(reasonValue));
    } finally {
      if (requestId === queueRequest.current) setLoading(false);
    }
  };

  useEffect(() => { void load(""); }, []);

  useEffect(() => {
    if (!job || TERMINAL_JOB_STATES.has(job.status)) return;
    let disposed = false;
    let timer: number | undefined;
    let failures = 0;
    const generation = selectionRequest.current;
    const jobId = job.job_id;
    const manualDocumentId = selected?.manual_document_id;
    const manualRevisionId = selected?.revision_id;
    const schedule = (delay: number) => {
      timer = window.setTimeout(() => void poll(), delay);
    };
    const poll = async () => {
      try {
        const next = await getPublishJob(jobId);
        if (disposed || generation !== selectionRequest.current) return;
        failures = 0;
        setPollError(null);
        setJob(next);
        if (next.status === "active") {
          setSuccess("候选 release 已通过验证并激活，当前 revision 现在可以按服务端检索状态展示。");
          if (manualDocumentId) {
            const view = await getManualDocument(manualDocumentId);
            if (disposed || generation !== selectionRequest.current) return;
            if (
              view.manual_document_id === manualDocumentId
              && view.revision_id === manualRevisionId
            ) {
              setDocument(view);
            } else {
              setDocument(null);
              setError("发布完成后检测到 revision 已变化，请重新选择并核对最新正文。");
            }
          }
          await load();
        } else if (next.status === "failed" || next.status === "blocked") {
          setError(next.error_message || next.error_code || `发布任务进入 ${next.status}`);
        } else {
          schedule(1_500);
        }
      } catch (reasonValue) {
        if (disposed || generation !== selectionRequest.current) return;
        failures += 1;
        setPollError(`发布任务状态读取失败，将自动重试：${describeApiError(reasonValue)}`);
        schedule(Math.min(15_000, 1_500 * (2 ** Math.min(failures, 4))));
      }
    };
    schedule(1_500);
    return () => {
      disposed = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [job?.job_id, job?.status, selected?.manual_document_id, selected?.revision_id]);

  const select = async (item: ManualQueueItem) => {
    const requestId = ++selectionRequest.current;
    setSelected(item);
    setDocument(null);
    setAudit([]);
    setJob(null);
    setReason("");
    setAuthorizationBasis("");
    setError(null);
    setPollError(null);
    setSuccess(null);
    try {
      const [view, trail] = await Promise.all([
        getManualDocument(item.manual_document_id),
        getAudit(item.manual_document_id),
      ]);
      if (requestId !== selectionRequest.current) return;
      if (
        view.manual_document_id !== item.manual_document_id
        || view.revision_id !== item.revision_id
      ) {
        setError("审核对象的 revision 已变化，请刷新队列并重新选择后再操作。");
        void load();
        return;
      }
      setDocument(view);
      setAudit(readRecords(trail, "events") || []);
      if (view.retrieval_status.job_id) {
        const nextJob = await getPublishJob(view.retrieval_status.job_id);
        if (requestId !== selectionRequest.current) return;
        setJob(nextJob);
      }
    } catch (reasonValue) {
      if (requestId === selectionRequest.current) setError(describeApiError(reasonValue));
    }
  };

  const act = async (action: ManualAction) => {
    const detailMatches = Boolean(
      selected
      && document
      && selected.manual_document_id === document.manual_document_id
      && selected.revision_id === document.revision_id
    );
    if (!selected || !document || !detailMatches) {
      setError("必须先成功读取并确认当前 revision 的候选正文，才能执行治理操作。");
      return;
    }
    const requiredCapability = ACTION_CAPABILITY[action];
    if (!auth.session?.capabilities.includes(requiredCapability)) {
      setError(`当前身份缺少 ${requiredCapability}，服务端不会接受该操作。`);
      return;
    }
    if (!reason.trim()) {
      setError("每次治理操作都必须填写原因。");
      return;
    }
    if (action === "publish" && !authorizationBasis.trim()) {
      setError("批准发布必须填写授权依据。");
      return;
    }
    setBusy(true);
    setError(null);
    setSuccess(null);
    const requestId = selectionRequest.current;
    const targetId = selected.manual_document_id;
    const targetRevision = selected.revision_id;
    try {
      const confirmed = await getManualDocument(targetId);
      if (requestId !== selectionRequest.current) return;
      if (
        confirmed.manual_document_id !== targetId
        || confirmed.revision_id !== targetRevision
      ) {
        setDocument(null);
        setError("执行前复核发现 revision 已变化；本次操作已取消，请重新审核最新正文。");
        void load();
        return;
      }
      setDocument(confirmed);
      const response = await actOnManualDocument(targetId, action, {
        note: reason.trim(),
        ...(action === "publish" ? {
          authorization_decision: "approved" as const,
          authorization_basis: authorizationBasis.trim(),
        } : {}),
      });
      if (requestId !== selectionRequest.current) return;
      if ("job_id" in response) {
        setJob(response);
        setSuccess(`${actionLabel(action)}已受理，任务 ${response.job_id} 正在 ${response.status}；激活前不会显示为可检索。`);
      } else {
        setSuccess(`${actionLabel(action)}已由服务端状态机接受。`);
      }
      setReason("");
      if (action === "publish") setAuthorizationBasis("");
      const [view, trail] = await Promise.all([
        getManualDocument(targetId),
        getAudit(targetId),
      ]);
      if (requestId !== selectionRequest.current) return;
      if (view.manual_document_id !== targetId || view.revision_id !== targetRevision) {
        setDocument(null);
        setError("操作后服务端 revision 已变化，请重新选择并核对最新正文。");
        void load();
        return;
      }
      setDocument(view);
      setAudit(readRecords(trail, "events") || []);
      await load();
    } catch (reasonValue) {
      setError(describeApiError(reasonValue));
    } finally {
      setBusy(false);
    }
  };

  const retry = async () => {
    if (!job || !job.retryable) return;
    if (!auth.session?.capabilities.includes("publication:retry")) {
      setError("当前身份缺少 publication:retry，不能重新入队发布任务。");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const next = await retryPublishJob(job.job_id);
      setJob(next);
      setSuccess(`发布任务 ${job.job_id} 已重新入队。`);
    } catch (reasonValue) {
      setError(describeApiError(reasonValue));
    } finally {
      setBusy(false);
    }
  };

  const refreshJob = async () => {
    if (!job) return;
    const requestId = selectionRequest.current;
    setBusy(true);
    setPollError(null);
    try {
      const next = await getPublishJob(job.job_id);
      if (requestId !== selectionRequest.current) return;
      setJob(next);
      if (next.status === "active" && selected) {
        const view = await getManualDocument(selected.manual_document_id);
        if (requestId === selectionRequest.current) {
          if (
            view.manual_document_id === selected.manual_document_id
            && view.revision_id === selected.revision_id
          ) {
            setDocument(view);
          } else {
            setDocument(null);
            setError("刷新后检测到 revision 已变化，请重新选择并核对最新正文。");
          }
        }
      }
    } catch (reasonValue) {
      if (requestId === selectionRequest.current) setPollError(describeApiError(reasonValue));
    } finally {
      if (requestId === selectionRequest.current) setBusy(false);
    }
  };

  const detailMatchesSelection = Boolean(
    selected
    && document
    && selected.manual_document_id === document.manual_document_id
    && selected.revision_id === document.revision_id
  );

  return (
    <div className="review-page">
      <PageHeader eyebrow="Governance · review queue" title="审核队列" description="仅处理人工来源文档；冻结 Git/PDF 语料按来源治理，不作为逐篇待审投稿。" actions={<div className="queue-filter"><label htmlFor="review-status">状态</label><select id="review-status" className="select" value={status} onChange={(event) => { setStatus(event.target.value); void load(event.target.value); }}><option value="">待审核</option><option value="draft">草稿</option><option value="in_review">审核中</option><option value="published">已发布</option><option value="rejected">已退回</option><option value="withdrawn">已撤回</option><option value="deprecated">已废弃</option><option value="archived">已归档</option></select></div>} />

      <div className="session-strip"><CheckCircle2 size={16} /><span>当前审核主体</span><strong>{auth.session?.principal_id || "会话身份未提供"}</strong><small>操作人与审计主体由 HttpOnly 会话决定，页面不接受手工填写。</small></div>
      {error ? <div className="notice danger" role="alert"><AlertTriangle size={16} /><span>{error}</span></div> : null}
      {pollError ? <div className="notice danger" role="alert"><AlertTriangle size={16} /><span>{pollError}</span></div> : null}
      {success ? <div className="notice success" role="status"><CheckCircle2 size={16} /><span>{success}</span></div> : null}

      <div className="review-layout">
        <Panel title={`人工来源内容 · ${queue.length}`} description="冻结 Git/PDF 语料已排除；这里只显示 manual/ 命名空间中的文档。" className="queue-panel">
          {loading ? <Skeleton rows={7} /> : queue.length ? (
            <div className="queue-list" role="list">
              {queue.map((item) => {
                const active = selected?.manual_document_id === item.manual_document_id;
                return (
                  <button className={active ? "queue-item active" : "queue-item"} type="button" disabled={busy} onClick={() => void select(item)} key={item.manual_document_id}>
                    <div><strong>{item.title || "未命名文档"}</strong><span className="mono">{item.file_path}</span></div>
                    <div className="tag-row"><StatusBadge kind={item.state} /><StatusBadge kind={item.retrieval_status.status} /></div>
                    <div className="queue-facts"><span>权威 {item.metadata.authority_level || "服务端未提供"}</span><span>授权 {item.metadata.authorization || "尚未审批"}</span><span>上传 {item.uploaded_by}</span></div>
                  </button>
                );
              })}
            </div>
          ) : <EmptyState kind="empty" title="当前筛选下没有人工文档" description="冻结 Git/PDF 语料不会进入该队列。" />}
        </Panel>

        <section className="review-detail">
          {!selected ? <Panel><EmptyState kind="empty" title="选择一条内容开始审核" description="将显示候选正文、来源、版本、授权、发布任务与审计历史。" /></Panel> : (
            <>
              <Panel title={selected.title || "未命名文档"} description={selected.manual_document_id} action={document?.searchable ? <Link className="button secondary small" to={`/documents/${encodeURIComponent(document.document_id)}`}>打开活动阅读页</Link> : undefined}>
                <div className="panel-body">
                  <div className="truth-grid"><TruthField label="人工文档 ID" value={selected.manual_document_id} /><TruthField label="当前 revision" value={document?.revision_id || selected.revision_id} /><TruthField label="活动 revision" value={document?.active_revision_id || selected.active_revision_id} /><TruthField label="人工状态" value={document?.state || selected.state} /><TruthField label="授权状态" value={document?.metadata.authorization || selected.metadata.authorization} variant="approval" /><TruthField label="检索状态" value={document?.retrieval_status.status || selected.retrieval_status.status} /><TruthField label="活动 release" value={document?.active_release_id} /><TruthField label="是否可检索" value={document?.searchable === true} /></div>
                  <CandidatePreview document={document} />
                </div>
              </Panel>

              <Panel title="执行人工文档状态动作" description="所有动作按 manual_document_id 调用人工状态机，服务端会话决定真实操作人。">
                <div className="governance-form">
                  <div className="form-grid"><div className="session-actor"><span>当前操作人</span><strong>{auth.session?.principal_id || "会话身份未提供"}</strong><small>由服务端会话确定</small></div><div className="field"><label>原因记录</label><input className="input" value={reason} onChange={(event) => setReason(event.target.value)} placeholder="必填：依据、修订意见或生命周期原因" /></div></div>
                  {(document?.state || selected.state) === "in_review" ? <div className="field"><label>批准发布的授权依据</label><textarea className="textarea" rows={3} value={authorizationBasis} onChange={(event) => setAuthorizationBasis(event.target.value)} placeholder="批准发布时必填，例如：内部原创并允许在本 Wiki 检索与 AI 引用" /></div> : null}
                  <div className="action-grid">{actions.map((action) => { const Icon = action.icon; const allowedByCapability = auth.session?.capabilities.includes(ACTION_CAPABILITY[action.id]) === true; const disabled = busy || !detailMatchesSelection || !allowedByCapability || Boolean(job && !TERMINAL_JOB_STATES.has(job.status)) || !isActionAllowed(action.id, document?.state || selected.state); return <button key={action.id} type="button" className={`button ${action.tone === "primary" ? "" : action.tone}`} disabled={disabled} title={allowedByCapability ? undefined : `缺少 ${ACTION_CAPABILITY[action.id]}`} onClick={() => void act(action.id)}><Icon size={14} />{action.label}</button>; })}</div>
                  {!detailMatchesSelection ? <p className="muted">操作已锁定：请等待当前文档与 revision 的候选详情读取完成。</p> : null}
                </div>
              </Panel>

              {job ? <PublicationJobPanel job={job} busy={busy} canRetry={auth.session?.capabilities.includes("publication:retry") === true} onRefresh={() => void refreshJob()} onRetry={() => void retry()} /> : null}

              <Panel title="审计历史" description="上传、编辑、审核、发布、撤回与恢复都由服务端按会话主体留痕。" action={<History size={16} />}>
                {audit.length ? <div className="audit-list">{audit.map((event, index) => <div key={readString(event, "event_id") || index}><span className="audit-dot" /><div><strong>{readString(event, "action") || "动作未提供"}</strong><p>{readString(event, "actor") || "操作人未提供"} · {readString(event, "occurred_at") || "时间未提供"}</p>{isRecord(event.after) ? <pre>{JSON.stringify(event.after, null, 2)}</pre> : null}</div></div>)}</div> : <EmptyState kind="empty" title="暂无审计事件" description="接口返回空列表；不能据此证明该对象从未发生变更。" />}
              </Panel>
            </>
          )}
        </section>
      </div>
    </div>
  );
}

function CandidatePreview({ document }: { document: ManualDetail | null }) {
  if (!document) return <div className="preview-placeholder">正在读取人工候选正文…</div>;
  return <details className="disclosure review-preview"><summary>候选正文与来源预览</summary><div className="preview-source"><TruthField label="登记空间" value={document.repo_path} /><TruthField label="文件路径" value={document.file_path} /><TruthField label="来源类型" value={document.metadata.source_kind} /><TruthField label="内容作者" value={document.metadata.author} /></div><MarkdownContent>{document.content}</MarkdownContent></details>;
}

function PublicationJobPanel({ job, busy, canRetry, onRefresh, onRetry }: { job: PublicationJob; busy: boolean; canRetry: boolean; onRefresh: () => void; onRetry: () => void }) {
  return <Panel title="发布任务" description="候选构建、验证和激活状态来自持久任务；active 前不代表可检索。">
    <div className="panel-body publication-job" data-testid="publication-job">
      <div className="job-heading"><StatusBadge kind={job.status} /><strong className="mono">{job.job_id}</strong></div>
      <div className="truth-grid"><TruthField label="阶段" value={job.stage} /><TruthField label="动作" value={job.action} /><TruthField label="父 release" value={job.parent_release_id} /><TruthField label="候选 release" value={job.candidate_release_id} /><TruthField label="尝试次数" value={`${job.attempts}/${job.max_attempts}`} /><TruthField label="错误代码" value={job.error_code} /></div>
      {job.error_message ? <div className="notice danger"><AlertTriangle size={15} /><span>{job.error_message}</span></div> : null}
      {Object.keys(job.progress).length ? <details className="diagnostics"><summary>任务进度详情</summary><pre>{JSON.stringify(job.progress, null, 2)}</pre></details> : null}
      <div className="action-grid"><button className="button secondary" type="button" disabled={busy} onClick={onRefresh}>立即刷新任务状态</button>{(job.status === "failed" || job.status === "blocked") ? <button className="button secondary" type="button" disabled={busy || !job.retryable || !canRetry} title={canRetry ? undefined : "缺少 publication:retry"} onClick={onRetry}>{!canRetry ? "当前身份无重试权限" : job.retryable ? "重新入队" : "当前错误不可重试"}</button> : null}</div>
    </div>
  </Panel>;
}

function isActionAllowed(action: ManualAction, state: string) {
  if (action === "publish" || action === "reject") return state === "in_review";
  if (action === "restore") return ["withdrawn", "deprecated", "archived"].includes(state);
  return state === "published";
}

function actionLabel(action: ManualAction) {
  return actions.find((item) => item.id === action)?.label || action;
}
