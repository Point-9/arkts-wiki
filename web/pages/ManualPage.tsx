import { AlertTriangle, Check, ChevronRight, Eye, FilePlus2, FileText, History, Send, ShieldCheck, Upload, X } from "lucide-react";
import { useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";

import {
  actOnManualDocument,
  describeApiError,
  getManualDocument,
  uploadManualDocument,
  uploadManualDocumentsBatch,
  type ManualBatchResult,
  type ManualDetail,
  type ManualDraft,
  type ManualMetadataPayload,
  type ManualUploadPayload,
} from "../api/client";
import { isRecord, readString } from "../api/records";
import { useAuth } from "../auth/AuthProvider";
import { EmptyState } from "../components/EmptyState";
import { MarkdownContent } from "../components/MarkdownContent";
import { PageHeader, Panel } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";

const initialForm = {
  space: "internal",
  path: "guides/new-document.md",
  title: "",
  upstreamUrl: "",
  author: "",
  platforms: "openharmony",
  apiLevels: "",
  language: "zh-CN",
  docType: "howto",
  arktsVersion: "",
};

export function ManualPage() {
  const auth = useAuth();
  const [form, setForm] = useState(initialForm);
  const [content, setContent] = useState("# 新文档\n\n在这里编写可验证的内容。\n");
  const [files, setFiles] = useState<File[]>([]);
  const [result, setResult] = useState<ManualDraft | null>(null);
  const [detail, setDetail] = useState<ManualDetail | null>(null);
  const [batchResult, setBatchResult] = useState<ManualBatchResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "error" | "success"; text: string } | null>(null);
  const [tab, setTab] = useState<"edit" | "preview">("edit");

  const manualId = result?.manual_document_id;
  const preview = detail?.preview || result?.preview;
  const history = detail?.history || [];
  const external = form.space === "external";
  const canSubmit = auth.session?.capabilities.includes("manual:submit") === true;

  const invalidateDraftResult = () => {
    setResult(null);
    setDetail(null);
    setBatchResult(null);
  };

  const updateForm = (patch: Partial<typeof initialForm>) => {
    invalidateDraftResult();
    setForm((value) => ({ ...value, ...patch }));
  };

  const openDraft = async (draft: ManualDraft) => {
    setResult(draft);
    setDetail(null);
    try {
      setDetail(await getManualDocument(draft.manual_document_id));
    } catch (reason) {
      setMessage({ kind: "error", text: `草稿 ${draft.manual_document_id} 已创建，但读取详情失败：${describeApiError(reason)}` });
    }
  };

  const upload = async (event: FormEvent) => {
    event.preventDefault();
    invalidateDraftResult();
    setBusy(true);
    setMessage(null);
    try {
      if (files.length > 1) {
        const payloads = await Promise.all(files.map(async (file) => buildUploadPayload(
          form,
          await readMarkdownFile(file),
          safePath(file.name),
          titleFromFile(file.name, ""),
          file.name,
        )));
        const batch = await uploadManualDocumentsBatch(payloads);
        setBatchResult(batch);
        if (!batch.accepted[0]) {
          setResult(null);
          setDetail(null);
        }
        const kind = batch.rejected.length ? "error" : "success";
        setMessage({
          kind,
          text: `批量处理完成：接受 ${batch.accepted.length}，拒绝 ${batch.rejected.length}。每一项结果均来自服务端批量端点。`,
        });
        if (batch.accepted[0]) await openDraft(batch.accepted[0]);
      } else {
        const selectedFile = files[0];
        const payloadContent = selectedFile ? await readMarkdownFile(selectedFile) : content;
        const path = selectedFile ? safePath(selectedFile.name) : form.path;
        const title = selectedFile ? titleFromFile(selectedFile.name, form.title) : form.title;
        const uploaded = await uploadManualDocument(buildUploadPayload(
          form,
          payloadContent,
          path,
          title,
          selectedFile?.name || null,
        ));
        setBatchResult(null);
        setMessage({ kind: "success", text: "格式、安全、解析、查重与元数据校验已通过；草稿已创建，尚未提交审核。" });
        await openDraft(uploaded);
      }
    } catch (reason) {
      setMessage({ kind: "error", text: describeApiError(reason) });
    } finally {
      setBusy(false);
    }
  };

  const submitReview = async () => {
    if (!manualId) return;
    if (!canSubmit) {
      setMessage({ kind: "error", text: "当前身份缺少 manual:submit，不能提交审核。" });
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await actOnManualDocument(manualId, "submit", { note: "" });
      setDetail(await getManualDocument(manualId));
      setMessage({ kind: "success", text: "已提交审核。发布仍须由审核流程完成，当前内容不会进入正式搜索。" });
    } catch (reason) {
      setMessage({ kind: "error", text: describeApiError(reason) });
    } finally {
      setBusy(false);
    }
  };

  const pickFiles = async (event: ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(event.target.files || []);
    if (selected.length) invalidateDraftResult();
    const invalid = selected.find((file) => !file.name.toLowerCase().endsWith(".md") || file.size > 1_048_576);
    if (invalid) {
      setMessage({ kind: "error", text: `${invalid.name} 不符合上传约束：仅 UTF-8 Markdown，单文件不超过 1 MiB。` });
      event.target.value = "";
      return;
    }
    setFiles(selected);
    if (selected.length === 1) {
      try {
        const text = await readMarkdownFile(selected[0]);
        setContent(text);
        setForm((value) => ({ ...value, path: safePath(selected[0].name), title: value.title || titleFromFile(selected[0].name, "") }));
      } catch (reason) {
        setFiles([]);
        setMessage({ kind: "error", text: describeApiError(reason) });
      }
    }
    event.target.value = "";
  };

  const currentState = detail?.state || result?.state;
  const retrieval = detail?.retrieval_status;

  return (
    <div className="manual-page">
      <PageHeader eyebrow="Editorial workflow" title="人工文档管理" description="上传或直接编辑 UTF-8 Markdown。每次修订都生成新 revision，经过预览与审核后才可能进入检索。" actions={<label className="button secondary file-button"><Upload size={14} />选择文件 / 批量<input type="file" accept=".md,text/markdown" multiple onChange={pickFiles} /></label>} />

      <div className="session-strip"><ShieldCheck size={16} /><span>当前登录上传人</span><strong>{auth.session?.principal_id || "会话身份未提供"}</strong><small>内容作者在元数据中单独记录，不能覆盖审计身份。</small></div>
      <div className="pipeline-ribbon" aria-label="发布前流水线">
        {["格式", "安全", "解析", "查重", "元数据", "预览", "审核"].map((step, index) => <span key={step}><i>{index + 1}</i>{step}{index < 6 ? <ChevronRight size={12} /> : null}</span>)}
      </div>

      {message ? <div className={`notice ${message.kind === "error" ? "danger" : "success"}`} role={message.kind === "error" ? "alert" : "status"}>{message.kind === "error" ? <AlertTriangle size={16} /> : <Check size={16} />}<div><strong>{message.kind === "error" ? "请求未通过" : "操作完成"}</strong><p>{message.text}</p></div></div> : null}

      <form onSubmit={upload} className="manual-layout">
        <section className="editor-column">
          <div className="editor-tabs"><button type="button" className={tab === "edit" ? "active" : ""} onClick={() => setTab("edit")}><FileText size={14} />编辑</button><button type="button" className={tab === "preview" ? "active" : ""} onClick={() => setTab("preview")}><Eye size={14} />本地预览</button><span>{content.length.toLocaleString()} 字符</span></div>
          {files.length > 1 ? (
            <div className="batch-preview">
              <h2>待上传批次 · {files.length} 个文件</h2>
              {files.map((file) => <div key={`${file.name}-${file.lastModified}-${file.size}`}><FileText size={15} /><span>{file.name}</span><small>{Math.ceil(file.size / 1024)} KiB</small><button type="button" aria-label={`移除 ${file.name}`} onClick={() => { invalidateDraftResult(); setFiles((items) => items.filter((item) => item !== file)); }}><X size={13} /></button></div>)}
              <p>将一次调用服务端批量端点；服务端对每一项分别返回 accepted 或 rejected。</p>
            </div>
          ) : tab === "edit" ? <textarea className="document-editor" aria-label="Markdown 正文" value={content} onChange={(event) => { invalidateDraftResult(); setContent(event.target.value); }} spellCheck={false} /> : <div className="local-preview"><MarkdownContent>{content}</MarkdownContent></div>}
        </section>

        <aside className="metadata-column">
          <Panel title="文档元数据" description="来源类型、权威等级与 dialect 由登记空间决定。">
            <div className="metadata-form">
              <Field label="登记空间"><select className="select" value={form.space} onChange={(event) => updateForm({ space: event.target.value })}><option value="internal">internal · 内部原创</option><option value="external">external · 外部资料</option></select></Field>
              <Field label="标题"><input className="input" required={files.length <= 1} value={form.title} onChange={(event) => updateForm({ title: event.target.value })} placeholder={files.length > 1 ? "批量时使用各文件名" : "文档标题"} /></Field>
              <Field label="逻辑路径"><input className="input mono" required pattern="^[^.]?[^\\]*\.md$" value={form.path} onChange={(event) => updateForm({ path: event.target.value })} disabled={files.length > 0} /></Field>
              {external ? <Field label="原始 URL"><input className="input" type="url" required value={form.upstreamUrl} onChange={(event) => updateForm({ upstreamUrl: event.target.value })} placeholder="https://…" /></Field> : <TruthField label="外部来源" value="not_applicable" variant="upstream-status" />}
              <Field label="内容作者"><input className="input" required value={form.author} onChange={(event) => updateForm({ author: event.target.value })} /></Field>
              <div className="form-grid compact">
                <Field label="平台"><input className="input" required value={form.platforms} onChange={(event) => updateForm({ platforms: event.target.value })} placeholder="逗号分隔" /></Field>
                <Field label="API Level"><input className="input" required value={form.apiLevels} onChange={(event) => updateForm({ apiLevels: event.target.value })} placeholder="例如 12, 13" /></Field>
                <Field label="语言"><select className="select" value={form.language} onChange={(event) => updateForm({ language: event.target.value })}><option value="zh-CN">简体中文</option><option value="en">English</option></select></Field>
                <Field label="文档类型"><select className="select" value={form.docType} onChange={(event) => updateForm({ docType: event.target.value })}><option value="tutorial">入门教程</option><option value="howto">开发指南</option><option value="reference">API 参考</option><option value="explanation">概念说明</option><option value="sample">示例</option><option value="troubleshooting">常见问题</option><option value="migration">迁移</option><option value="release_note">版本说明</option><option value="candidate">候选资料</option><option value="ai_draft">AI 草稿</option></select></Field>
                <Field label="ArkTS 版本"><input className="input" value={form.arktsVersion} onChange={(event) => updateForm({ arktsVersion: event.target.value })} placeholder="未知可留空" /></Field>
                <TruthField label="上传授权事实" value="pending" variant="approval" />
              </div>
            </div>
          </Panel>
          <button className="button upload-draft" type="submit" disabled={busy || (files.length <= 1 && !form.title) || !form.author || !form.apiLevels}><FilePlus2 size={15} />{busy ? "校验中…" : files.length > 1 ? `校验并创建 ${files.length} 个草稿` : "校验并创建草稿"}</button>
        </aside>
      </form>

      {batchResult ? <BatchResults result={batchResult} busy={busy} onOpen={(draft) => void openDraft(draft)} /> : null}

      {result ? (
        <section className="manual-result-grid">
          <Panel title="服务端预览" description="来自解析后的结构，不以本地预览冒充。">
            <div className="panel-body">
              <div className="truth-grid"><TruthField label="草稿 ID" value={manualId} /><TruthField label="文档 ID" value={result.document_id} /><TruthField label="当前 revision" value={detail?.revision_id || result.revision_id} /><TruthField label="活动 revision" value={detail?.active_revision_id} /><TruthField label="活动 release" value={detail?.active_release_id} /><TruthField label="状态" value={currentState} /></div>
              {preview ? <><div className="divider" /><div className="truth-grid"><TruthField label="解析标题" value={preview.title} /><TruthField label="章节数" value={preview.sections} /><TruthField label="切片数" value={preview.chunks} /><TruthField label="字符数" value={preview.chars} /><TruthField label="服务端来源类型" value={detail?.metadata.source_kind || result.metadata.source_kind} /><TruthField label="服务端权威等级" value={detail?.metadata.authority_level || result.metadata.authority_level} /></div></> : null}
            </div>
          </Panel>
          <Panel title="审核与检索状态" description="只有活动 release 确认包含当前 revision 后才显示为可检索。">
            <div className="panel-body review-submit-box"><div><ShieldCheck size={22} /><span><StatusBadge kind={retrieval?.status || currentState} /><small>{detail?.searchable === true ? "已进入活动检索" : "尚未进入活动检索"}</small></span></div><button className="button" type="button" disabled={busy || !canSubmit || !["draft", "rejected"].includes(currentState || "")} title={canSubmit ? undefined : "缺少 manual:submit"} onClick={submitReview}><Send size={14} />{canSubmit ? "提交审核" : "当前身份无提交权限"}</button></div>
            <div className="truth-grid compact"><TruthField label="发布任务" value={retrieval?.job_id} /><TruthField label="候选 release" value={retrieval?.candidate_release_id} /><TruthField label="检索错误" value={retrieval?.error_code} /><TruthField label="登录上传人" value={detail?.uploaded_by || auth.session?.principal_id} /></div>
          </Panel>
        </section>
      ) : null}

      {result ? <Panel title="修订历史" description="新上传不会原地覆盖；每次 revision 均保留。" action={<History size={16} />}>
        {history.length ? <div className="history-list">{history.map((item, index) => <div key={readString(item, "revision_id") || index}><i /><div><strong className="mono">{readString(item, "revision_id") || "revision 未提供"}</strong><p>{readString(item, "state") || "状态未提供"} · {readString(item, "occurred_at") || readString(item, "edited_at") || readString(item, "at") || "时间未提供"}</p></div></div>)}</div> : <EmptyState kind="empty" title="暂无历史记录" description="服务端未返回历史，不能据此推断从未修订。" />}
      </Panel> : null}
    </div>
  );
}

function BatchResults({ result, busy, onOpen }: { result: ManualBatchResult; busy: boolean; onOpen: (draft: ManualDraft) => void }) {
  return <Panel title="批量上传逐项结果" description={`接受 ${result.accepted.length}，拒绝 ${result.rejected.length}。`}>
    <div className="batch-results">
      {result.accepted.map((draft) => <div className="batch-result accepted" key={draft.manual_document_id}><Check size={15} /><span><strong>{draft.file_path}</strong><small className="mono">{draft.manual_document_id} · {draft.state}</small></span><button className="button secondary small" type="button" disabled={busy} onClick={() => onOpen(draft)}>查看</button></div>)}
      {result.rejected.map((item, index) => <div className="batch-result rejected" key={`${readString(item, "path") || "rejected"}-${index}`}><AlertTriangle size={15} /><span><strong>{readString(item, "path") || "路径未提供"}</strong><small>{formatRejected(item)}</small></span></div>)}
    </div>
  </Panel>;
}

function Field({ label, children }: { label: string; children: ReactNode }) { return <div className="field"><label>{label}</label>{children}</div>; }
function csv(value: string) { return value.split(",").map((item) => item.trim()).filter(Boolean); }
function buildMetadata(form: typeof initialForm, title: string): ManualMetadataPayload {
  const apiLevels = csv(form.apiLevels).map((item) => Number(item));
  if (!apiLevels.length || apiLevels.some((item) => !Number.isInteger(item) || item < 0)) {
    throw new Error("API Level 必须是逗号分隔的非负整数。");
  }
  return {
    title,
    author: form.author,
    platforms: csv(form.platforms),
    api_levels: apiLevels,
    language: form.language,
    doc_type: form.docType,
    authorization: "pending",
    edited_at: new Date().toISOString(),
    arkts_language_version: form.arktsVersion || null,
    upstream_url: form.space === "external" ? form.upstreamUrl : null,
  };
}
function buildUploadPayload(form: typeof initialForm, content: string, path: string, title: string, originalFilename: string | null): ManualUploadPayload {
  return { space: form.space, path, content, metadata: buildMetadata(form, title), original_filename: originalFilename };
}
async function readMarkdownFile(file: File): Promise<string> {
  const text = await file.text();
  if (text.includes("\uFFFD")) throw new Error(`${file.name} 不是有效的 UTF-8 文本。`);
  return text;
}
function safePath(name: string) { return name.replace(/[^A-Za-z0-9\u4e00-\u9fff._-]/g, "-").replace(/^\.+/, "") || "document.md"; }
function titleFromFile(name: string, fallback: string) { return fallback || name.replace(/\.md$/i, "").replace(/[-_]+/g, " "); }
function formatRejected(item: Record<string, unknown>) {
  if (!isRecord(item)) return "服务端未提供结构化拒绝原因";
  return [readString(item, "stage"), readString(item, "code"), readString(item, "message") || readString(item, "error")].filter(Boolean).join(" · ") || "服务端未提供拒绝原因";
}
