import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { getHealth, type HealthStatus } from "./health";
import { BillingDashboard } from "./BillingDashboard";
import { ExperimentDashboard } from "./ExperimentDashboard";
import "./styles.css";

function App() {
  const [status, setStatus] = useState<HealthStatus | "checking">("checking");

  useEffect(() => {
    const controller = new AbortController();
    void getHealth(controller.signal).then((result) => {
      if (!controller.signal.aborted) {
        setStatus(result);
      }
    });
    return () => controller.abort();
  }, []);

  const statusText = {
    checking: "Checking backend…",
    healthy: "Backend and database are healthy",
    unavailable: "Backend or database is unavailable",
  };

  return (
    <main>
      <h1>Fulcrum</h1>
      <p role="status">{statusText[status]}</p>
      <BillingDashboard />
      <ExperimentDashboard />
    </main>
  );
}

const root = document.getElementById("root");
if (!root) {
  throw new Error("Missing application root");
}

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
