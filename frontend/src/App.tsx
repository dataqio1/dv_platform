import { lazy, Suspense, useEffect } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import Shell from "./components/Shell";
import FeedbackWidget from "./components/FeedbackWidget";
import { Spinner } from "./components/ui";
import { usePrefs } from "./prefs";

// Route-level code splitting: each page is its own chunk, so the first load doesn't pull in every
// screen (admin, compares, the observability charts, …). The Shell/frame stays eager.
const Preferences = lazy(() => import("./pages/Preferences"));
const Connections = lazy(() => import("./pages/Connections"));
const ConfirmWatch = lazy(() => import("./pages/ConfirmWatch"));
const Monitors = lazy(() => import("./pages/Monitors"));
const MonitorDetail = lazy(() => import("./pages/MonitorDetail"));
const CreateMonitor = lazy(() => import("./pages/CreateMonitor"));
const TableObservability = lazy(() => import("./pages/TableObservability"));
const ProjectWorkspace = lazy(() => import("./pages/DataValidation"));
const CompareFromIncident = lazy(() =>
  import("./pages/DataValidation").then((m) => ({ default: m.CompareFromIncident })));
const FindColumn = lazy(() => import("./pages/FindColumn"));
const AutosysGraph = lazy(() => import("./pages/AutosysGraph"));
const CompareDetail = lazy(() => import("./pages/CompareDetail"));
const CompareEdit = lazy(() => import("./pages/CompareEdit"));
const CompareClone = lazy(() => import("./pages/CompareClone"));
const CompareBatchDetail = lazy(() => import("./pages/CompareBatchDetail"));
const CompareBatchEdit = lazy(() => import("./pages/CompareBatchEdit"));
const Incidents = lazy(() => import("./pages/Incidents"));
const Projects = lazy(() => import("./pages/Projects"));
const Reports = lazy(() => import("./pages/Reports"));
const AdminLayout = lazy(() => import("./pages/admin/AdminLayout"));
const AdminMembers = lazy(() => import("./pages/admin/Members"));
const AdminAccess = lazy(() => import("./pages/admin/Access"));
const AdminOrganization = lazy(() => import("./pages/admin/Organization"));
const AdminTeams = lazy(() => import("./pages/admin/Teams"));
const AdminAudit = lazy(() => import("./pages/admin/AuditLog"));
const AdminSystem = lazy(() => import("./pages/admin/SystemInfo"));
const AdminIntegrations = lazy(() => import("./pages/admin/Integrations"));
const AdminCompute = lazy(() => import("./pages/admin/Compute"));
const AdminEtlTools = lazy(() => import("./pages/admin/EtlTools"));
const AdminFeedback = lazy(() => import("./pages/admin/Feedback"));

// Top-level sections we remember as "where the user last was".
const SECTIONS = ["observability", "validation", "find-column", "reports", "incidents", "connections"];

// Send the user back to the section they last used.
function RootRedirect() {
  const { prefs, loaded } = usePrefs();
  if (!loaded) return null;
  const last =
    typeof prefs.lastSection === "string" && SECTIONS.includes(prefs.lastSection)
      ? prefs.lastSection
      : "observability";
  return <Navigate to={`/${last}`} replace />;
}

// Persist the current top-level section so we can restore it next login.
function SectionTracker() {
  const { setPref } = usePrefs();
  const loc = useLocation();
  useEffect(() => {
    const seg = loc.pathname.split("/")[1];
    if (SECTIONS.includes(seg)) setPref("lastSection", seg);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loc.pathname]);
  return null;
}

export default function App() {
  return (
    <>
      <SectionTracker />
      <Shell>
        <Suspense fallback={<div className="grid place-items-center py-24"><Spinner /></div>}>
        <Routes>
          <Route path="/" element={<RootRedirect />} />
          <Route path="/observability" element={<Monitors />} />
          <Route path="/observability/new" element={<CreateMonitor />} />
          <Route path="/observability/:monitorId/edit" element={<CreateMonitor />} />
          <Route path="/observability/:monitorId" element={<MonitorDetail />} />
          <Route path="/jobs" element={<AutosysGraph />} />
          <Route path="/observability/:monitorId/tables/:tableRef" element={<TableObservability />} />
          {/* Project-first: the project list, then a project's test cases. */}
          <Route path="/validation" element={<Projects />} />
          <Route path="/validation/projects/:projectId" element={<ProjectWorkspace />} />
          <Route path="/validation/batch/:batchId/edit" element={<CompareBatchEdit />} />
          <Route path="/validation/batch/:batchId" element={<CompareBatchDetail />} />
          <Route path="/validation/from-incident" element={<CompareFromIncident />} />
          <Route path="/validation/:jobId/edit" element={<CompareEdit />} />
          <Route path="/validation/:jobId/clone" element={<CompareClone />} />
          <Route path="/validation/:jobId" element={<CompareDetail />} />
          {/* Find Column — value → table/column locator (Value Locator MVP) */}
          <Route path="/find-column" element={<FindColumn />} />
          {/* Legacy links */}
          <Route path="/projects" element={<Navigate to="/validation" replace />} />
          <Route path="/validation/projects" element={<Navigate to="/validation" replace />} />
          <Route path="/reports" element={<Reports />} />
          <Route path="/reports/:reportId" element={<Reports />} />
          <Route path="/incidents" element={<Incidents />} />
          {/* Connections now live under Administration; keep old links working. */}
          <Route path="/connections" element={<Navigate to="/admin/connections" replace />} />
          <Route path="/connections/:connectionId/watch" element={<ConfirmWatch />} />
          <Route path="/settings" element={<Preferences />} />
          {/* Admin — RBAC-gated shell with a left-rail; each section checks its own permission. */}
          <Route path="/admin" element={<AdminLayout />}>
            <Route index element={<Navigate to="members" replace />} />
            <Route path="members" element={<AdminMembers />} />
            <Route path="access" element={<AdminAccess />} />
            <Route path="connections" element={<Connections />} />
            <Route path="etl-tools" element={<AdminEtlTools />} />
            <Route path="compute" element={<AdminCompute />} />
            <Route path="integrations" element={<AdminIntegrations />} />
            <Route path="organization" element={<AdminOrganization />} />
            <Route path="teams" element={<AdminTeams />} />
            <Route path="feedback" element={<AdminFeedback />} />
            <Route path="audit" element={<AdminAudit />} />
            <Route path="system" element={<AdminSystem />} />
          </Route>
          <Route path="*" element={<Navigate to="/observability" replace />} />
        </Routes>
        </Suspense>
        <FeedbackWidget />
      </Shell>
    </>
  );
}
