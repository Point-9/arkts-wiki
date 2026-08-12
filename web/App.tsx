import { Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";

import { AppLayout } from "./components/AppLayout";
import { RequireAuth } from "./auth/AuthProvider";
import { AiPage } from "./pages/AiPage";
import { DocumentPage } from "./pages/DocumentPage";
import { DocumentsOverviewPage } from "./pages/DocumentsOverviewPage";
import { HealthPage } from "./pages/HealthPage";
import { LoginPage } from "./pages/LoginPage";
import { ManualPage } from "./pages/ManualPage";
import { ReviewPage } from "./pages/ReviewPage";
import { RulesPage } from "./pages/RulesPage";
import { SearchPage } from "./pages/SearchPage";
import { SourcesPage } from "./pages/SourcesPage";
import { SymbolPage } from "./pages/SymbolPage";

export function App() {
  return (
    <Routes>
      <Route element={<AppLayout />}>
        <Route index element={<SearchPage />} />
        <Route path="search" element={<Navigate to="/" replace />} />
        <Route path="doc/:documentRevision" element={<SnapshotRedirect />} />
        <Route path="documents" element={<DocumentsOverviewPage />} />
        <Route path="documents/:documentId" element={<DocumentPage />} />
        <Route path="ai" element={<AiPage />} />
        <Route path="login" element={<LoginPage />} />
        <Route path="symbol/:symbolId" element={<SymbolRedirect />} />
        <Route path="symbols/:symbolId" element={<SymbolPage />} />
        <Route path="manual" element={<RequireAuth capability="manual:edit"><ManualPage /></RequireAuth>} />
        <Route path="admin/review" element={<RequireAuth capability="manual:review"><ReviewPage /></RequireAuth>} />
        <Route path="catalog/sources" element={<SourcesPage />} />
        <Route path="catalog/rules" element={<RulesPage />} />
        <Route path="catalog/health" element={<HealthPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

function SnapshotRedirect() {
  const { documentRevision = "" } = useParams<{ documentRevision: string }>();
  const { hash } = useLocation();
  const separator = documentRevision.lastIndexOf("@");

  if (separator <= 0 || separator === documentRevision.length - 1) {
    return <Navigate to="/" replace />;
  }

  const documentId = documentRevision.slice(0, separator);
  const revisionId = documentRevision.slice(separator + 1);
  const destination = `/documents/${encodeURIComponent(documentId)}?revision=${encodeURIComponent(revisionId)}${hash}`;
  return <Navigate to={destination} replace />;
}

function SymbolRedirect() {
  const { symbolId = "" } = useParams<{ symbolId: string }>();
  const { hash } = useLocation();
  if (!symbolId) return <Navigate to="/" replace />;
  return <Navigate to={`/symbols/${encodeURIComponent(symbolId)}${hash}`} replace />;
}
