import { AlertTriangle, KeyRound, LogIn } from "lucide-react";
import { useState, type FormEvent } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";

import { describeApiError } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { PageHeader, Panel } from "../components/Page";

export function LoginPage() {
  const auth = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const returnTo = safeReturnTo(searchParams.get("returnTo"));

  if (auth.status === "authenticated") {
    return <Navigate to={returnTo} replace />;
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await auth.login({ username: username.trim(), password });
      navigate(returnTo, { replace: true });
    } catch (reason) {
      setError(describeApiError(reason));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login-page">
      <PageHeader
        eyebrow="Administration"
        title="管理员登录"
        description="登录只用于人工文档、审核、发布任务与草稿保存；Wiki 搜索、阅读和 AI 提问仍可匿名使用。"
      />
      <Panel title="本地管理员会话" description="密码不会写入 Wiki、发布资产或浏览器本地存储。" className="login-panel">
        <form className="login-form" onSubmit={submit}>
          <div className="login-mark" aria-hidden="true"><KeyRound size={24} /></div>
          {error ? <div className="notice danger" role="alert"><AlertTriangle size={16} /><span>{error}</span></div> : null}
          <div className="field">
            <label htmlFor="login-username">管理员账号</label>
            <input id="login-username" className="input" autoComplete="username" required value={username} onChange={(event) => setUsername(event.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="login-password">密码</label>
            <input id="login-password" className="input" type="password" autoComplete="current-password" required value={password} onChange={(event) => setPassword(event.target.value)} />
          </div>
          <button className="button" type="submit" disabled={busy || !username.trim() || !password}>
            <LogIn size={15} />{busy ? "登录中…" : "登录"}
          </button>
        </form>
      </Panel>
    </div>
  );
}

function safeReturnTo(value: string | null): string {
  if (!value || !value.startsWith("/") || value.startsWith("//")) return "/";
  return value;
}
