import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { Navigate, useLocation } from "react-router-dom";

import {
  AUTH_REQUIRED_EVENT,
  getSession,
  isAuthenticationError,
  login as requestLogin,
  logout as requestLogout,
  type AuthSession,
  type LoginPayload,
} from "../api/client";

type AuthStatus = "loading" | "anonymous" | "authenticated";

interface AuthContextValue {
  status: AuthStatus;
  session: AuthSession | null;
  error: Error | null;
  login: (payload: LoginPayload) => Promise<AuthSession>;
  logout: () => Promise<void>;
  refresh: () => Promise<AuthSession | null>;
}
const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [session, setSession] = useState<AuthSession | null>(null);
  const [error, setError] = useState<Error | null>(null);

  const becomeAnonymous = useCallback(() => {
    setSession(null);
    setStatus("anonymous");
  }, []);

  const refresh = useCallback(async () => {
    setError(null);
    try {
      const current = await getSession();
      setSession(current);
      setStatus("authenticated");
      return current;
    } catch (reason) {
      becomeAnonymous();
      if (!isAuthenticationError(reason)) {
        setError(reason instanceof Error ? reason : new Error(String(reason)));
      }
      return null;
    }
  }, [becomeAnonymous]);

  useEffect(() => {
    const requireLogin = () => becomeAnonymous();
    window.addEventListener(AUTH_REQUIRED_EVENT, requireLogin);
    void refresh();
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, requireLogin);
  }, [becomeAnonymous, refresh]);

  const login = useCallback(async (payload: LoginPayload) => {
    setError(null);
    const current = await requestLogin(payload);
    setSession(current);
    setStatus("authenticated");
    return current;
  }, []);

  const logout = useCallback(async () => {
    setError(null);
    try {
      await requestLogout();
      becomeAnonymous();
    } catch (reason) {
      if (isAuthenticationError(reason)) {
        becomeAnonymous();
        return;
      }
      const nextError = reason instanceof Error ? reason : new Error(String(reason));
      setError(nextError);
      throw nextError;
    }
  }, [becomeAnonymous]);

  const value = useMemo<AuthContextValue>(() => ({
    status,
    session,
    error,
    login,
    logout,
    refresh,
  }), [error, login, logout, refresh, session, status]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used inside AuthProvider");
  return value;
}

export function RequireAuth({
  capability,
  children,
}: {
  capability?: string;
  children: ReactNode;
}) {
  const auth = useAuth();
  const location = useLocation();

  if (auth.status === "loading") {
    return <div className="auth-state" role="status">正在检查管理员会话…</div>;
  }
  if (auth.status === "anonymous") {
    const target = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to={`/login?returnTo=${encodeURIComponent(target)}`} replace />;
  }
  if (capability && !auth.session?.capabilities.includes(capability)) {
    return (
      <div className="notice danger auth-state" role="alert">
        <div>
          <strong>当前身份权限不足</strong>
          <p>服务端会话缺少能力：<span className="mono">{capability}</span>。请联系管理员配置权限。</p>
        </div>
      </div>
    );
  }
  return children;
}
