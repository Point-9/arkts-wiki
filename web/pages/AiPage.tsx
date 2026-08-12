import { AlertTriangle, ArrowRight, Bot, Check, FileText, LoaderCircle, LogIn, Paperclip, Save, Square, Sparkles, X } from "lucide-react";
import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";

import { describeApiError, saveDraft } from "../api/client";
import { AIStreamError, streamAIResponse, type AIError, type AIResponse } from "../api/sse";
import { useAuth } from "../auth/AuthProvider";
import { MarkdownContent } from "../components/MarkdownContent";
import { NoticeStack } from "../components/NoticeStack";
import { PageHeader, Panel } from "../components/Page";
import { StatusBadge } from "../components/StatusBadge";
import { TruthField } from "../components/TruthField";
import {
  clearPendingAiDraft,
  readPendingAiDraft,
  rememberPendingAiDraft,
} from "../state/pendingAiDraft";

const suggestions = [
  "解释 @BuilderParam 的使用限制，并给出最小示例",
  "这段 ForEach 代码为什么出现重复 key 警告？",
  "从 ArkTS 1.1 迁移到 1.2 时联合类型要注意什么？",
];

export function AiPage() {
  const auth = useAuth();
  const navigate = useNavigate();
  const [restoredDraft] = useState(() => readPendingAiDraft());
  const [question, setQuestion] = useState(restoredDraft?.question || "");
  const [submittedQuestion, setSubmittedQuestion] = useState(restoredDraft?.question || "");
  const [material, setMaterial] = useState("");
  const [materialName, setMaterialName] = useState<string | null>(null);
  const [streamedContent, setStreamedContent] = useState(restoredDraft?.response.content || "");
  const [response, setResponse] = useState<AIResponse | null>(restoredDraft?.response || null);
  const [error, setError] = useState<Error | null>(null);
  const [streaming, setStreaming] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<Record<string, unknown> | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const controllerRef = useRef<AbortController | null>(null);

  const ask = async (event?: FormEvent) => {
    event?.preventDefault();
    const text = question.trim();
    if (!text || streaming) return;
    const controller = new AbortController();
    controllerRef.current = controller;
    clearPendingAiDraft();
    setSubmittedQuestion(text);
    setStreamedContent("");
    setResponse(null);
    setError(null);
    setSaved(null);
    setSaveError(null);
    setStreaming(true);
    try {
      const finalResponse = await streamAIResponse(
        { question: text, user_material: material },
        (delta) => setStreamedContent((content) => content + delta),
        { signal: controller.signal },
      );
      setStreamedContent(finalResponse.content);
      setResponse(finalResponse);
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason : new Error(String(reason)));
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      setStreaming(false);
    }
  };

  const save = async () => {
    if (!response || saving) return;
    if (auth.status !== "authenticated") {
      rememberPendingAiDraft(submittedQuestion, response);
      navigate("/login?returnTo=%2Fai");
      return;
    }
    if (!auth.session?.capabilities.includes("ai_draft:save")) {
      setSaveError("当前身份缺少 ai_draft:save，不能保存 AI 草稿。");
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      const savedDraft = await saveDraft({ question: submittedQuestion, response: { ...response } });
      setSaved(savedDraft);
      clearPendingAiDraft(response.request_id);
    } catch (reason) {
      setSaveError(describeApiError(reason));
    } finally {
      setSaving(false);
    }
  };

  const attach = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.size > 1_048_576) {
      setError(new Error("临时材料超过 1 MiB；为避免意外外发，请缩小后重试。"));
      return;
    }
    setMaterial(await file.text());
    setMaterialName(file.name);
    event.target.value = "";
  };

  return (
    <div className="ai-page">
      <PageHeader
        eyebrow="Evidence-assisted synthesis"
        title="AI 助手"
        description="先检索同一知识快照，再按你的任务生成自适应建议。Wiki 事实、AI 判断与未确认事项保留来源边界。"
        actions={<span className="temporary-pill"><Sparkles size={13} />回答默认临时，不自动保存</span>}
      />

      <div className="ai-layout">
        <section className="ai-conversation">
          {!streamedContent && !streaming && !error ? (
            <div className="ai-empty">
              <div className="ai-orb"><Bot size={28} /></div>
              <h2>把问题、预期效果或错误现场交给我</h2>
              <p>可以包含错误码、日志、ArkTS 代码或 JSON5 配置。报告结构会随问题变化，不套固定章节模板。</p>
              <div className="prompt-suggestions">
                {suggestions.map((suggestion) => <button type="button" key={suggestion} onClick={() => setQuestion(suggestion)}>{suggestion}<ArrowRight size={13} /></button>)}
              </div>
            </div>
          ) : null}

          {streamedContent || streaming ? (
            <article className="ai-report" aria-live="polite" data-testid="ai-report">
              <header className="ai-report-header">
                <div className={streaming ? "stream-indicator active" : "stream-indicator"}><span />{streaming ? "正在生成建议" : "建议报告"}</div>
                {response ? <span className="mono">{response.request_id}</span> : <span className="muted">来源将在完整响应后显示</span>}
              </header>
              <MarkdownContent citationLink={(index) => response?.citations?.some((item) => item.index === index) ? `#citation-${index}` : undefined}>{streamedContent}</MarkdownContent>
              {streaming ? <span className="typing-caret" aria-hidden="true" /> : null}
            </article>
          ) : null}

          {error ? <AIErrorPanel error={error} retry={() => void ask()} /> : null}

          {response ? (
            <div className="ai-final-sections">
              <NoticeStack notices={response.notices} />
              {response.follow_up_questions?.length ? (
                <Panel title="可以继续澄清" description="这些问题来自完整报告，不要求固定状态机。">
                  <div className="follow-up-list">{response.follow_up_questions.map((item) => <button type="button" key={item} onClick={() => setQuestion(item)}>{item}<ArrowRight size={13} /></button>)}</div>
                </Panel>
              ) : null}
              {response.citations?.length ? <CitationList response={response} /> : null}
              {response.diagnostics ? (
                <details className="diagnostics"><summary>请求诊断（默认折叠）</summary><pre>{JSON.stringify(response.diagnostics, null, 2)}</pre><p>诊断不展示模型内部思维过程。</p></details>
              ) : null}
            </div>
          ) : null}
        </section>

        <aside className="ai-composer-panel">
          <form onSubmit={ask} className="ai-composer">
            <div className="field">
              <label htmlFor="ai-question">问题或需求说明</label>
              <textarea id="ai-question" className="textarea" value={question} onChange={(event) => setQuestion(event.target.value)} placeholder="描述你正在实现什么、遇到的错误，以及适用版本……" rows={8} />
            </div>
            <div className="material-box">
              <div className="material-heading"><Paperclip size={15} /><span>本次会话临时材料</span></div>
              {materialName ? (
                <div className="attached-file"><FileText size={16} /><div><strong>{materialName}</strong><small>{material.length.toLocaleString()} 字符</small></div><button type="button" aria-label="移除临时材料" onClick={() => { setMaterial(""); setMaterialName(null); }}><X size={14} /></button></div>
              ) : (
                <label className="attach-label"><input type="file" accept=".md,.txt,.ets,.ts,.json,.json5" onChange={attach} /><Paperclip size={14} />选择文本、代码或配置</label>
              )}
              <p>仅用于本次会话；不进入公共知识库、普通备份或他人检索，默认在会话结束后 24 小时内删除。</p>
            </div>
            <button className="button ai-submit" type="submit" disabled={!question.trim() || streaming}>
              {streaming ? <><LoaderCircle className="spin" size={16} />生成中</> : <><Sparkles size={16} />生成建议</>}
            </button>
            {streaming ? <button className="button secondary" type="button" onClick={() => controllerRef.current?.abort()}><Square size={13} />停止生成</button> : null}
          </form>

          <div className="save-box" data-testid="draft-controls">
            <div><Save size={16} /><span><strong>建议草稿</strong><small>{auth.status === "authenticated" ? "保存后仍是未审核草稿，不进入正式搜索。" : "AI 提问可匿名使用；回答仅在本标签页内存中等待登录，不写入浏览器存储。"}</small></span></div>
            <button className="button secondary" type="button" disabled={!response || saving || Boolean(saved) || auth.status === "loading" || (auth.status === "authenticated" && !auth.session?.capabilities.includes("ai_draft:save"))} onClick={save}>{saved ? <Check size={14} /> : auth.status === "authenticated" ? <Save size={14} /> : <LogIn size={14} />}{saving ? "保存中" : saved ? "已保存为草稿" : auth.status === "authenticated" ? auth.session?.capabilities.includes("ai_draft:save") ? "保存为建议草稿" : "当前身份无保存权限" : "登录后保存"}</button>
            {saveError ? <p className="danger-text" role="alert">{saveError}</p> : null}
            {saved ? <p className="success-text mono">草稿 {String(saved.draft_id || "ID 尚未返回")} · unreviewed</p> : null}
          </div>
        </aside>
      </div>
    </div>
  );
}

function CitationList({ response }: { response: AIResponse }) {
  return (
    <Panel title="来源索引" description="仅在完整 response 事件后建立编号映射。" className="citations-panel">
      <ol className="citation-list">
        {response.citations?.map((citation) => {
          const detail = citation.result_kind === "symbol" && citation.symbol_id ? `/symbols/${encodeURIComponent(citation.symbol_id)}` : citation.document_id ? `/documents/${encodeURIComponent(citation.document_id)}` : undefined;
          return (
            <li id={`citation-${citation.index}`} key={citation.index} data-testid={`citation-${citation.index}`}>
              <a className="citation-number" href={`#citation-${citation.index}`}>[{citation.index}]</a>
              <div className="citation-content">
                <strong>{detail ? <Link to={detail}>{citation.title}</Link> : citation.title}</strong>
                <p>{[citation.section_path, citation.locator, citation.applicable_version].filter(Boolean).join(" · ") || "定位信息尚未提供"}</p>
                <div className="tag-row"><StatusBadge kind={citation.lifecycle_state} /><span className="tag">权威 {citation.authority_level || "未知"}</span></div>
                <div className="citation-links"><a href={citation.snapshot_url} target="_blank" rel="noreferrer">内部固定链接</a>{citation.upstream_url ? <a href={citation.upstream_url} target="_blank" rel="noreferrer">外部来源</a> : <span>外部来源：尚未提供</span>}</div>
              </div>
            </li>
          );
        })}
      </ol>
    </Panel>
  );
}

function AIErrorPanel({ error, retry }: { error: Error; retry: () => void }) {
  const detail: AIError | null = error instanceof AIStreamError ? error.detail : null;
  return (
    <div className="ai-error" role="alert" data-testid="ai-error">
      <AlertTriangle size={21} />
      <div>
        <p className="eyebrow">{detail?.error_code || "request_failed"} · {detail?.http_status || "HTTP 未知"}</p>
        <h2>{detail?.message || error.message}</h2>
        <div className="ai-error-facts">
          <TruthField label="请求 ID" value={detail?.request_id} />
          <TruthField label="是否可重试" value={detail?.retryable} />
          <TruthField label="建议重试时间" value={detail?.retry_after == null ? null : String(detail.retry_after)} />
        </div>
      </div>
      {detail?.retryable !== false ? <button className="button secondary" type="button" onClick={retry}>重试</button> : null}
    </div>
  );
}
