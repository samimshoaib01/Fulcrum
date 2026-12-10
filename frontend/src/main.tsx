import { StrictMode, useEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";
import { getHealth, type HealthStatus } from "./health";
import { BillingDashboard } from "./BillingDashboard";
import { ExperimentDashboard } from "./ExperimentDashboard";
import { RequestsPage } from "./RequestsPage";
import { Playground } from "./Playground";
import { OverviewDashboard } from "./OverviewDashboard";
import { ModelsPage } from "./ModelsPage";
import { RulesPage } from "./RulesPage";
import { BenchmarksPage } from "./BenchmarksPage";
import { request } from "./api";
import { ApiKeysPage } from "./ApiKeysPage";
import { WatchDemoLink } from "./WatchDemoLink";
import { CreateWorkspace, Members, WorkspaceAccess } from "./WorkspaceAccess";
import { WorkspaceContext, type Workspace } from "./workspaceApi";
import "./styles.css";
import "./requests.css";
import "./theme.css";
import "./manage.css";
import "./access.css";

const pages = [
  { id: "overview", label: "Overview", icon: "◫" },
  { id: "requests", label: "Requests", icon: "▤" },
  { id: "playground", label: "Playground", icon: "▷" },
  { id: "models", label: "Models & providers", icon: "◉" },
  { id: "rules", label: "Rules", icon: "≡" },
  { id: "billing", label: "Spend & budgets", icon: "◈" },
  { id: "experiments", label: "Experiments", icon: "◇" },
  { id: "benchmarks", label: "Benchmarks", icon: "▥" },
  { id: "api-keys", label: "API keys", icon: "⚿" },
  { id: "members", label: "Members", icon: "◌" },
] as const;

function activeRoute() {
  const [section, id] = window.location.hash.slice(1).split("/");
  return { page: pages.find((page) => page.id === section) ?? pages[0], id };
}

function Dashboard({ workspaces, update, signOut }: {
  workspaces: Workspace[]; update: (rows: Workspace[]) => void; signOut: () => void;
}) {
  const [selected, setSelected] = useState("");
  const [creating, setCreating] = useState(false);
  const workspace = workspaces.find((row) => row.id === selected) ?? workspaces[0];
  const api = useMemo(() => {
    if (!workspace) return null;
    const url = (path: string) => `/workspaces/${workspace.id}${path}`;
    const scopedRequest: typeof request = (path, options, acceptError) => request(url(path), options, acceptError);
    return { workspace, url, request: scopedRequest };
  }, [workspace]);
  const [route, setRoute] = useState(activeRoute);
  const [status, setStatus] = useState<HealthStatus | "checking">("checking");
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme === "dark" ? "dark" : "light");

  function toggleTheme() {
    const next = theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("fulcrum.theme", next); } catch {}
    setTheme(next);
  }

  useEffect(() => {
    function onNavigate() {
      setRoute(activeRoute());
      window.scrollTo(0, 0);
    }
    window.addEventListener("hashchange", onNavigate);
    return () => window.removeEventListener("hashchange", onNavigate);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void getHealth(controller.signal).then((result) => {
      if (!controller.signal.aborted) setStatus(result);
    });
    return () => controller.abort();
  }, []);

  const statusText = { checking: "Checking backend", healthy: "Backend healthy", unavailable: "Backend unavailable" };

  function switchWorkspace(id: string) {
    setSelected(id);
    setCreating(false);
    window.location.hash = "overview";
    setRoute(activeRoute());
  }

  function onCreate(row: Workspace) {
    update([...workspaces, row]);
    switchWorkspace(row.id);
  }

  if (!workspace || !api) return <section className="workspace-access trace-panel">
    <h1>Create a workspace</h1><CreateWorkspace onCreate={onCreate} />
    <button className="request-button secondary" type="button" onClick={signOut}>Sign out</button>
  </section>;

  const visiblePages = pages.filter((page) => (page.id !== "members" || workspace.role === "owner")
    && (page.id !== "playground" || workspace.role !== "viewer")
    && (page.id !== "api-keys" || workspace.role === "owner" || workspace.role === "admin"));

  return (
    <div className="workspace">
      <aside className="workspace-nav">
        <a className="workspace-brand" href="#overview"><span aria-hidden="true">F</span>Fulcrum</a>
        <div className="workspace-selector">
          <label>Workspace<select value={workspace.id} onChange={(event) => switchWorkspace(event.target.value)}>
            {workspaces.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}
          </select></label>
          {!workspace.demo && <button className="request-button secondary" type="button" onClick={() => setCreating(!creating)}>
            {creating ? "Cancel" : "New workspace"}
          </button>}
        </div>
        <nav aria-label="Workspace">
          {visiblePages.map((page) => <a key={page.id} href={`#${page.id}`}
            aria-current={route.page.id === page.id ? "page" : undefined}>
            <i aria-hidden="true">{page.icon}</i><span>{page.label}</span>
          </a>)}
        </nav>
      </aside>
      <div className="workspace-area">
        <header className="workspace-top"><span>{route.page.label}{route.id && route.page.id === "requests" ? " / Details" : ""}</span>
          <div className="workspace-top-actions">
            <WatchDemoLink />
            <button className="request-button secondary" type="button" onClick={signOut}>Sign out</button>
            <span className={`workspace-health health-${status}`} role="status">{statusText[status]}</span>
            <button className="request-button secondary theme-toggle" type="button" onClick={toggleTheme}>
              {theme === "dark" ? "Light mode" : "Dark mode"}
            </button>
          </div>
        </header>
        <WorkspaceContext.Provider key={workspace.id} value={api}>
        <main className="workspace-main">
          {creating ? <section className="trace-panel workspace-member-panel">
            <h1>New workspace</h1><CreateWorkspace onCreate={onCreate} />
          </section> : !visiblePages.includes(route.page) ? <p role="alert">Your workspace role cannot open this page.</p> : <>
          {route.page.id === "overview" && <OverviewDashboard onHealth={setStatus} />}
          {route.page.id === "requests" && <RequestsPage id={route.id} />}
          {route.page.id === "playground" && <Playground key={route.id ?? ""} initialRuleSetId={route.id} />}
          {route.page.id === "models" && <ModelsPage />}
          {route.page.id === "rules" && <RulesPage />}
          {route.page.id === "billing" && <BillingDashboard />}
          {route.page.id === "experiments" && <ExperimentDashboard />}
          {route.page.id === "benchmarks" && <BenchmarksPage />}
          {route.page.id === "members" && <Members />}
          {route.page.id === "api-keys" && <ApiKeysPage />}
          </>}
        </main>
        </WorkspaceContext.Provider>
      </div>
    </div>
  );
}

const root = document.getElementById("root");
if (!root) throw new Error("Missing application root");

createRoot(root).render(<StrictMode><WorkspaceAccess>{(workspaces, update, signOut) =>
  <Dashboard workspaces={workspaces} update={update} signOut={signOut} />
}</WorkspaceAccess></StrictMode>);
