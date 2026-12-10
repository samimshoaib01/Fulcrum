import { StrictMode, useEffect, useState } from "react";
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
import "./styles.css";
import "./requests.css";
import "./theme.css";
import "./manage.css";

const pages = [
  { id: "overview", label: "Overview", icon: "◫" },
  { id: "requests", label: "Requests", icon: "▤" },
  { id: "playground", label: "Playground", icon: "▷" },
  { id: "models", label: "Models & providers", icon: "◉" },
  { id: "rules", label: "Rules", icon: "≡" },
  { id: "billing", label: "Spend & budgets", icon: "◈" },
  { id: "experiments", label: "Experiments", icon: "◇" },
  { id: "benchmarks", label: "Benchmarks", icon: "▥" },
] as const;

function activeRoute() {
  const [section, id] = window.location.hash.slice(1).split("/");
  return { page: pages.find((page) => page.id === section) ?? pages[0], id };
}

function App() {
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

  return (
    <div className="workspace">
      <aside className="workspace-nav">
        <a className="workspace-brand" href="#overview"><span aria-hidden="true">F</span>Fulcrum</a>
        <nav aria-label="Workspace">
          {pages.map((page) => <a key={page.id} href={`#${page.id}`}
            aria-current={route.page.id === page.id ? "page" : undefined}>
            <i aria-hidden="true">{page.icon}</i><span>{page.label}</span>
          </a>)}
        </nav>
      </aside>
      <div className="workspace-area">
        <header className="workspace-top"><span>{route.page.label}{route.id && route.page.id === "requests" ? " / Details" : ""}</span>
          <div className="workspace-top-actions">
            <span className={`workspace-health health-${status}`} role="status">{statusText[status]}</span>
            <button className="request-button secondary theme-toggle" type="button" onClick={toggleTheme}>
              {theme === "dark" ? "Light mode" : "Dark mode"}
            </button>
          </div>
        </header>
        <main className="workspace-main">
          {route.page.id === "overview" && <OverviewDashboard onHealth={setStatus} />}
          {route.page.id === "requests" && <RequestsPage id={route.id} />}
          {route.page.id === "playground" && <Playground key={route.id ?? ""} initialRuleSetId={route.id} />}
          {route.page.id === "models" && <ModelsPage />}
          {route.page.id === "rules" && <RulesPage />}
          {route.page.id === "billing" && <BillingDashboard />}
          {route.page.id === "experiments" && <ExperimentDashboard />}
          {route.page.id === "benchmarks" && <BenchmarksPage />}
        </main>
      </div>
    </div>
  );
}

const root = document.getElementById("root");
if (!root) throw new Error("Missing application root");

createRoot(root).render(<StrictMode><App /></StrictMode>);
