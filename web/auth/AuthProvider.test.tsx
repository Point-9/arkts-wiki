import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AUTH_REQUIRED_EVENT } from "../api/client";
import { AuthProvider, RequireAuth, useAuth } from "./AuthProvider";

const api = vi.hoisted(() => ({
  getSession: vi.fn(),
  login: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("../api/client", () => ({
  AUTH_REQUIRED_EVENT: "arkts-wiki:auth-required",
  getSession: api.getSession,
  login: api.login,
  logout: api.logout,
  isAuthenticationError: (reason: unknown) => (
    reason instanceof Error && (reason as Error & { status?: number }).status === 401
  ),
}));

const SESSION = {
  principal_id: "admin",
  roles: ["admin", "editor", "reviewer", "release_manager"],
  capabilities: ["manual:edit", "manual:review"],
  session_id: "session-test",
  authenticated_at: "2026-01-05T00:00:00Z",
  expires_at: "2026-01-06T00:00:00Z",
};

describe("AuthProvider and RequireAuth", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.getSession.mockResolvedValue(SESSION);
    api.login.mockResolvedValue(SESSION);
    api.logout.mockResolvedValue({ principal_id: "admin", logged_out: true });
  });

  it("loads the HttpOnly-backed session before rendering a protected route", async () => {
    renderProtected();
    expect(screen.getByText("正在检查管理员会话…")).toBeInTheDocument();
    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(api.getSession).toHaveBeenCalledTimes(1);
  });

  it("redirects an anonymous request to login with its original target", async () => {
    api.getSession.mockRejectedValue(authError());
    renderProtected("/manual?from=test");
    expect(await screen.findByText("login route")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/login?returnTo=%2Fmanual%3Ffrom%3Dtest");
  });

  it("invalidates the client session when a protected request reports 401", async () => {
    renderProtected();
    expect(await screen.findByText("protected content")).toBeInTheDocument();
    act(() => window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT)));
    expect(await screen.findByText("login route")).toBeInTheDocument();
  });

  it("surfaces missing capabilities instead of hiding the authorization failure", async () => {
    api.getSession.mockResolvedValue({ ...SESSION, capabilities: ["manual:edit"] });
    renderProtected();
    expect(await screen.findByText("当前身份权限不足")).toBeInTheDocument();
    expect(screen.getByText("manual:review")).toBeInTheDocument();
  });

  it("logs out through the server and clears the local session", async () => {
    render(
      <MemoryRouter>
        <AuthProvider><LogoutProbe /></AuthProvider>
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "logout probe" }));
    expect(await screen.findByText("anonymous session")).toBeInTheDocument();
    expect(api.logout).toHaveBeenCalledTimes(1);
  });
});

function renderProtected(initialEntry = "/manual") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <AuthProvider>
        <Routes>
          <Route path="/manual" element={<RequireAuth capability="manual:review"><div>protected content</div></RequireAuth>} />
          <Route path="/login" element={<><div>login route</div><LocationProbe /></>} />
        </Routes>
      </AuthProvider>
    </MemoryRouter>,
  );
}

function LocationProbe() {
  const auth = useAuth();
  const location = useLocation();
  return <span data-testid="location">{location.pathname}{location.search} · {auth.status}</span>;
}

function LogoutProbe() {
  const auth = useAuth();
  if (auth.status === "authenticated") {
    return <button type="button" onClick={() => void auth.logout()}>logout probe</button>;
  }
  return <span>{auth.status === "anonymous" ? "anonymous session" : "loading session"}</span>;
}

function authError() {
  return Object.assign(new Error("authentication_required"), { status: 401 });
}
