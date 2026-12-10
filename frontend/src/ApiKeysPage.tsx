import { useEffect, useState, type FormEvent } from "react";
import { useWorkspaceApi } from "./workspaceApi";

type Scope = "generate" | "models:read";
type Key = {
  id: string;
  name: string;
  scopes: Scope[];
  version: number;
  created_at: string;
  rotated_at: string | null;
  revoked_at: string | null;
};
type IssuedKey = { key: Key; secret: string };
const jsonHeaders = { "Content-Type": "application/json" };

export function ApiKeysPage() {
  const { request, url } = useWorkspaceApi();
  const baseUrl = new URL(url("/v1"), window.location.origin).href;
  const [keys, setKeys] = useState<Key[]>([]);
  const [issued, setIssued] = useState<IssuedKey | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    void request<Key[]>("/api-keys", { signal: controller.signal }).then(setKeys).catch((error: Error) => {
      if (!controller.signal.aborted) setError(error.message);
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [request]);

  async function run(action: () => Promise<void>) {
    setError("");
    setIssued(null);
    setBusy(true);
    try {
      await action();
    } catch (error) {
      setError(error instanceof Error ? error.message : "Could not update the API key.");
    } finally {
      setBusy(false);
    }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    await run(async () => {
      const result = await request<IssuedKey>("/api-keys", {
        method: "POST", headers: jsonHeaders,
        body: JSON.stringify({ name: fields.get("name"), scopes: fields.getAll("scopes") }),
      });
      setKeys((current) => [result.key, ...current]);
      setIssued(result);
      form.reset();
    });
  }

  async function rotate(key: Key) {
    if (!window.confirm(`Rotate ${key.name}? Its current secret will stop working immediately.`)) return;
    await run(async () => {
      const result = await request<IssuedKey>(`/api-keys/${key.id}/rotate`, {
        method: "POST", headers: jsonHeaders, body: JSON.stringify({ version: key.version }),
      });
      setKeys((current) => current.map((row) => row.id === key.id ? result.key : row));
      setIssued(result);
    });
  }

  async function revoke(key: Key) {
    if (!window.confirm(`Revoke ${key.name}? Its secret will stop working immediately.`)) return;
    await run(async () => {
      await request<void>(`/api-keys/${key.id}`, { method: "DELETE" });
      setKeys((current) => current.map((row) => row.id === key.id
        ? { ...row, revoked_at: new Date().toISOString() } : row));
    });
  }

  return <section className="trace-panel workspace-member-panel">
    <h1>API keys</h1>
    <div className="workspace-access-form">
      <label>OpenAI-compatible base URL
        <input readOnly value={baseUrl} onFocus={(event) => event.target.select()} />
      </label>
    </div>
    {error && <p role="alert" className="request-error">{error}</p>}
    {issued && <div className="workspace-access-form" role="status">
      <label>Copy this secret now. Fulcrum shows it once.
        <input readOnly value={issued.secret} onFocus={(event) => event.target.select()} autoComplete="off" />
      </label>
      <button className="request-button secondary" type="button" onClick={() => setIssued(null)}>Done</button>
    </div>}
    <ul className="workspace-member-list">
      {keys.map((key) => <li key={key.id}>
        <div><strong>{key.name}</strong><div>{key.scopes.join(", ")} · {key.revoked_at ? "Revoked" : `Version ${key.version}`}</div></div>
        {!key.revoked_at && <div className="request-actions">
          <button className="request-button secondary" type="button" disabled={busy} onClick={() => void rotate(key)}>Rotate</button>
          <button className="request-button secondary" type="button" disabled={busy} onClick={() => void revoke(key)}>Revoke</button>
        </div>}
      </li>)}
    </ul>
    <form className="workspace-access-form" onSubmit={(event) => void create(event)}>
      <label>Key name<input name="name" required maxLength={100} /></label>
      <fieldset>
        <legend>Permissions</legend>
        <label className="key-scope"><input type="checkbox" name="scopes" value="generate" defaultChecked />Generate responses</label>
        <label className="key-scope"><input type="checkbox" name="scopes" value="models:read" />Read model catalog</label>
      </fieldset>
      <button className="request-button primary" disabled={busy}>Create key</button>
    </form>
  </section>;
}
