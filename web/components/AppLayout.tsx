import {
  ArrowLeft,
  BookOpen,
  Bot,
  ChevronRight,
  CircleGauge,
  Database,
  FileInput,
  GitBranch,
  Library,
  LogIn,
  LogOut,
  PanelLeftClose,
  Search,
  ShieldCheck,
  Sparkles,
  UserRound,
} from "lucide-react";
import { useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";

import { describeApiError } from "../api/client";
import { useAuth } from "../auth/AuthProvider";

const navGroups = [
  {
    label: "知识工作台",
    items: [
      { to: "/", label: "文档搜索", icon: Search, exact: true },
      { to: "/ai", label: "AI 助手", icon: Sparkles },
      { to: "/documents", label: "文档总览", icon: BookOpen, exact: true },
    ],
  },
  {
    label: "内容治理",
    items: [
      { to: "/manual", label: "人工文档", icon: FileInput },
      { to: "/admin/review", label: "审核队列", icon: ShieldCheck },
    ],
  },
  {
    label: "系统目录",
    items: [
      { to: "/catalog/sources", label: "冻结来源", icon: Database },
      { to: "/catalog/rules", label: "规则与发布", icon: GitBranch },
      { to: "/catalog/health", label: "缺口与告警", icon: CircleGauge },
    ],
  },
];

export function AppLayout() {
  const [collapsed, setCollapsed] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const [loggingOut, setLoggingOut] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  const auth = useAuth();

  const goBack = () => {
    const historyIndex: unknown = window.history.state?.idx;
    if (typeof historyIndex === "number" && historyIndex > 0) {
      navigate(-1);
      return;
    }
    navigate("/", { replace: true });
  };

  const signOut = async () => {
    setLoggingOut(true);
    setLogoutError(null);
    try {
      await auth.logout();
    } catch (reason) {
      setLogoutError(describeApiError(reason));
    } finally {
      setLoggingOut(false);
    }
  };

  return (
    <div className={collapsed ? "app-shell sidebar-collapsed" : "app-shell"}>
      <aside className="sidebar" aria-label="主导航">
        <div className="brand-row">
          <NavLink to="/" className="brand" aria-label="ArkTS Wiki 首页">
            <span className="brand-mark"><Library size={20} /></span>
            <span className="brand-copy">
              <strong>ArkTS Wiki</strong>
              <small>Traceable knowledge</small>
            </span>
          </NavLink>
          <button
            className="icon-button sidebar-toggle"
            type="button"
            aria-label={collapsed ? "展开导航" : "收起导航"}
            onClick={() => setCollapsed((value) => !value)}
          >
            <PanelLeftClose size={18} />
          </button>
        </div>

        <nav className="nav-groups">
          {navGroups.map((group) => (
            <section className="nav-group" key={group.label}>
              <p className="nav-group-label">{group.label}</p>
              {group.items.map((item) => {
                const Icon = item.icon;
                const isPlaceholderDetail = item.to.endsWith("/demo");
                return (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.exact}
                    className={({ isActive }) =>
                      `nav-item ${isActive && !isPlaceholderDetail ? "active" : ""}`
                    }
                    title={item.label}
                  >
                    <Icon size={18} />
                    <span>{item.label}</span>
                    <ChevronRight className="nav-chevron" size={14} />
                  </NavLink>
                );
              })}
            </section>
          ))}
        </nav>

        <div className="sidebar-foot">
          <div className="release-dot" aria-hidden="true" />
          <div>
            <span>search-contract 2.1</span>
            <small>固定基线 · 非实时上游</small>
          </div>
        </div>
      </aside>

      <div className="workspace">
        <header className="topbar">
          <div className="topbar-leading">
            <button className="topbar-back" type="button" aria-label="返回上一步" title="返回上一步" onClick={goBack}>
              <ArrowLeft size={16} />
              <span>返回上一步</span>
            </button>
            <div className="breadcrumb">
              <span>知识库</span>
              <ChevronRight size={14} />
              <strong>{routeLabel(location.pathname)}</strong>
            </div>
          </div>
          <div className="topbar-actions">
            <span className="environment-pill"><span />本地发布</span>
            {auth.status === "authenticated" && auth.session ? (
              <div className="session-control">
                <span className="session-principal" title={auth.session.roles.join("、")}><UserRound size={15} />{auth.session.principal_id}</span>
                <button className="icon-button" type="button" aria-label="退出管理员会话" disabled={loggingOut} onClick={() => void signOut()}><LogOut size={16} /></button>
              </div>
            ) : auth.status === "anonymous" ? (
              <NavLink className="session-login" to={`/login?returnTo=${encodeURIComponent(`${location.pathname}${location.search}${location.hash}`)}`}><LogIn size={15} />管理员登录</NavLink>
            ) : null}
            <NavLink className="assistant-shortcut" to="/ai">
              <Bot size={17} />
              询问助手
            </NavLink>
          </div>
        </header>
        {logoutError ? <div className="topbar-error" role="alert">退出失败：{logoutError}</div> : null}
        <main className="content" id="main-content">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

function routeLabel(pathname: string) {
  if (pathname === "/") return "文档搜索";
  if (pathname === "/documents") return "文档总览";
  if (pathname.startsWith("/documents/")) return "文档阅读";
  if (pathname.startsWith("/symbols/")) return "组件与规范";
  if (pathname === "/ai") return "AI 助手";
  if (pathname === "/login") return "管理员登录";
  if (pathname === "/manual") return "人工文档";
  if (pathname === "/admin/review") return "审核队列";
  if (pathname === "/catalog/sources") return "冻结来源";
  if (pathname === "/catalog/rules") return "规则与发布";
  if (pathname === "/catalog/health") return "缺口与告警";
  return "ArkTS Wiki";
}
