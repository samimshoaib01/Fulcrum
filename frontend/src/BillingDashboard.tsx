import { useEffect, useState, type FormEvent } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";

type ProfileSettings = {
  daily_budget_usd: string | null;
  monthly_budget_usd: string | null;
  timezone: string;
  baseline_model_id: string | null;
};

type Profile = ProfileSettings & { id: string };

type ModelCost = {
  model_id: string;
  provider: string;
  spent_usd: string;
  pending_usd: string;
  attempts: number;
};

type PeriodUsage = {
  spent_usd: string;
  pending_usd: string;
  remaining_usd: string | null;
  estimated_savings_usd: string | null;
  compared_requests: number;
  excluded_requests: number;
  resets_at: string;
  models: ModelCost[];
};

type BillingReport = {
  profile: Profile;
  comparison_model_id: string | null;
  daily: PeriodUsage;
  monthly: PeriodUsage;
};

const initialSettings: ProfileSettings = {
  daily_budget_usd: null,
  monthly_budget_usd: null,
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  baseline_model_id: null,
};
const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumSignificantDigits: 9 });

function usd(amount: string) {
  return money.format(Number(amount));
}

function PeriodCard({ title, usage, timezone }: { title: string; usage: PeriodUsage; timezone: string }) {
  const reset = new Intl.DateTimeFormat(undefined, {
    timeZone: timezone, dateStyle: "medium", timeStyle: "short",
  }).format(new Date(usage.resets_at));
  return (
    <section className="billing-card">
      <h3>{title}</h3>
      <dl>
        <dt>Spend from reported usage</dt><dd>{usd(usage.spent_usd)}</dd>
        <dt>Pending</dt><dd>{usd(usage.pending_usd)}</dd>
        <dt>Remaining</dt><dd>{usage.remaining_usd === null ? "No limit" : usd(usage.remaining_usd)}</dd>
        <dt>Estimated savings</dt>
        <dd>{usage.estimated_savings_usd !== null && usage.compared_requests > 0
          ? usd(usage.estimated_savings_usd) : "—"}</dd>
        <dt>Resets</dt><dd>{reset}</dd>
      </dl>
      {usage.compared_requests + usage.excluded_requests > 0 && (
        <p>{usage.compared_requests} compared · {usage.excluded_requests} excluded</p>
      )}
      {usage.models.length > 0 && (
        <details>
          <summary>Spend by model</summary>
          <table>
            <thead><tr><th>Model</th><th>Spend</th><th>Pending</th></tr></thead>
            <tbody>{usage.models.map((row) => (
              <tr key={row.model_id}>
                <th scope="row">{row.model_id}</th><td>{usd(row.spent_usd)}</td><td>{usd(row.pending_usd)}</td>
              </tr>
            ))}</tbody>
          </table>
        </details>
      )}
    </section>
  );
}

export function BillingDashboard() {
  const { request, workspace } = useWorkspaceApi();
  const profileStorageKey = `fulcrum.billing-profile.${workspace.id}`;
  const canManage = workspace.role === "owner" || workspace.role === "admin";
  const [profileId, setProfileId] = useState(() => window.localStorage.getItem(profileStorageKey));
  const [settings, setSettings] = useState(initialSettings);
  const [models, setModels] = useState<string[]>([]);
  const [report, setReport] = useState<BillingReport | null>(null);
  const [comparison, setComparison] = useState("");
  const [openId, setOpenId] = useState("");
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const profile = profileId ? request<Profile>(`/billing/profiles/${profileId}`, options) : Promise.resolve(null);
    void Promise.all([
      request<string[]>("/billing/models", options), request<Profile[]>("/billing/profiles", options), profile,
    ])
      .then(([available, savedProfiles, saved]) => {
        if (controller.signal.aborted) return;
        setModels(available);
        setProfiles(savedProfiles);
        if (saved) setSettings(saved);
      })
      .catch((problem: Error) => {
        if (!controller.signal.aborted) setError(problem.message);
      });
    return () => controller.abort();
  }, [profileId, request, refresh]);

  useEffect(() => {
    if (!profileId) return;
    const controller = new AbortController();
    const query = comparison ? `?comparison_model_id=${encodeURIComponent(comparison)}` : "";
    void request<BillingReport>(`/billing/profiles/${profileId}/usage${query}`, { signal: controller.signal })
      .then((usage) => {
        if (!controller.signal.aborted) setReport(usage);
      })
      .catch((problem: Error) => {
        if (!controller.signal.aborted) setError(problem.message);
      });
    return () => controller.abort();
  }, [profileId, comparison, refresh]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError("");
    const { daily_budget_usd, monthly_budget_usd, timezone, baseline_model_id } = settings;
    try {
      const saved = await request<Profile>(profileId ? `/billing/profiles/${profileId}` : "/billing/profiles", {
        method: profileId ? "PUT" : "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ daily_budget_usd, monthly_budget_usd, timezone, baseline_model_id }),
      });
      window.localStorage.setItem(profileStorageKey, saved.id);
      setSettings(saved);
      setProfileId(saved.id);
      setRefresh((version) => version + 1);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not save the billing profile.");
    } finally {
      setSaving(false);
    }
  }

  async function openProfile(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    try {
      const saved = await request<Profile>(`/billing/profiles/${encodeURIComponent(openId.trim())}`);
      window.localStorage.setItem(profileStorageKey, saved.id);
      setSettings(saved);
      setReport(null);
      setComparison("");
      setProfileId(saved.id);
      setOpenId("");
      setRefresh((version) => version + 1);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not open the billing profile.");
    }
  }

  const modelOptions = models.map((id) => <option key={id} value={id}>{id}</option>);
  return (
    <section className="billing">
      <h2>Spend and budgets</h2>
      {error && <p role="alert">{error}</p>}
      <form className="billing-form" onSubmit={save}>
        <label>Daily limit (USD)
          <input inputMode="decimal" placeholder="No limit" value={settings.daily_budget_usd ?? ""}
            onChange={(event) => setSettings({ ...settings, daily_budget_usd: event.target.value || null })} />
        </label>
        <label>Monthly limit (USD)
          <input inputMode="decimal" placeholder="No limit" value={settings.monthly_budget_usd ?? ""}
            onChange={(event) => setSettings({ ...settings, monthly_budget_usd: event.target.value || null })} />
        </label>
        <label>Budget time zone
          <input required value={settings.timezone} onChange={(event) => setSettings({ ...settings, timezone: event.target.value })} />
        </label>
        <label>Default comparison model
          <select value={settings.baseline_model_id ?? ""}
            onChange={(event) => setSettings({ ...settings, baseline_model_id: event.target.value || null })}>
            <option value="">None</option>{modelOptions}
          </select>
        </label>
        <button disabled={saving || !canManage} type="submit">{profileId ? "Save settings" : "Create billing profile"}</button>
      </form>
      <details className="profile-picker">
        <summary>Open another profile</summary>
        <form className="billing-toolbar" onSubmit={openProfile}>
          <label>Billing profile
            <select required value={openId} onChange={(event) => setOpenId(event.target.value)}>
              <option value="">Select a profile</option>
              {profiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.id}</option>)}
            </select>
          </label>
          <button type="submit">Open profile</button>
        </form>
      </details>
      {profileId && (
        <>
          <label>Billing profile ID
            <input className="profile-id" readOnly value={profileId} />
          </label>
          <p>Include this ID as <code>billing_profile_id</code> in generation requests.</p>
          <div className="billing-toolbar">
            <label>Compare savings against
              <select value={comparison} onChange={(event) => setComparison(event.target.value)}>
                <option value="">Use profile default</option>{modelOptions}
              </select>
            </label>
            <button type="button" onClick={() => { setError(""); setRefresh((version) => version + 1); }}>Refresh spend</button>
          </div>
          {report && (<>
            <ExportButtons name="fulcrum-spend" data={report} rows={(["daily", "monthly"] as const).flatMap((period) => {
              const { models, ...totals } = report[period];
              return [{ period, ...totals }, ...models.map((row) => ({ period, ...row }))];
            })} />
            <div className="billing-grid">
              <PeriodCard title="Today" usage={report.daily} timezone={report.profile.timezone} />
              <PeriodCard title="This month" usage={report.monthly} timezone={report.profile.timezone} />
            </div>
          </>)}
        </>
      )}
    </section>
  );
}
