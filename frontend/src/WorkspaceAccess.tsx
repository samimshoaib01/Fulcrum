import { useEffect, useState, type FormEvent } from "react";
import { ApiError, request } from "./api";
import { useWorkspaceApi, type Role, type Workspace } from "./workspaceApi";

const message = (error: unknown) => error instanceof Error ? error.message : "The request failed.";

export function WorkspaceAccess({ children }: { children: (workspaces: Workspace[], update: (rows: Workspace[]) => void, signOut: () => void) => React.ReactNode }) {
  const [workspaces, setWorkspaces] = useState<Workspace[] | null>(null);
  const [signedOut, setSignedOut] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    try {
      setWorkspaces(await request<Workspace[]>("/auth/workspaces"));
      setSignedOut(false);
      setError("");
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        setWorkspaces(null);
        setSignedOut(true);
      } else {
        setError(message(error));
      }
    }
  }

  useEffect(() => { void load(); }, []);

  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    const form = new FormData(event.currentTarget);
    try {
      await request<void>("/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: form.get("username"), password: form.get("password") }),
      });
      await load();
    } catch (error) {
      setError(message(error));
    } finally {
      setBusy(false);
    }
  }

  async function signOut() {
    try {
      await request<void>("/auth/logout", { method: "POST" });
      setWorkspaces(null);
      setSignedOut(true);
      setError("");
    } catch (error) {
      setError(message(error));
    }
  }

  return <>
    {workspaces && children(workspaces, setWorkspaces, () => { void signOut(); })}
    {(!workspaces || error) && <section className="workspace-access trace-panel">
      {!workspaces && <h1>{signedOut ? "Sign in to Fulcrum" : "Fulcrum"}</h1>}
      {error && <p className="request-error" role="alert">{error}</p>}
      {signedOut ? <form className="workspace-access-form" onSubmit={login}>
        <label>Username<input name="username" autoComplete="username" required maxLength={64} /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required maxLength={256} /></label>
        <button className="request-button primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
      </form> : !workspaces && (error
        ? <button className="request-button secondary" onClick={() => void load()}>Retry</button>
        : <p role="status">Checking session…</p>)}
    </section>}
  </>;
}

export function CreateWorkspace({ onCreate }: { onCreate: (row: Workspace) => void }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    setBusy(true);
    setError("");
    try {
      const row = await request<Workspace>("/auth/workspaces", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: new FormData(form).get("name") }),
      });
      form.reset();
      onCreate(row);
    } catch (error) {
      setError(message(error));
    } finally {
      setBusy(false);
    }
  }

  return <form className="workspace-access-form" onSubmit={create}>
    <label>Workspace name<input name="name" required maxLength={100} /></label>
    <button className="request-button primary" disabled={busy}>Create workspace</button>
    {error && <p className="request-error" role="alert">{error}</p>}
  </form>;
}

type Member = { username: string; role: Role };

export function Members() {
  const { request } = useWorkspaceApi();
  const [rows, setRows] = useState<Member[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void request<Member[]>("/members", { signal: controller.signal }).then(setRows).catch((error) => {
      if (!controller.signal.aborted) setError(message(error));
    });
    return () => controller.abort();
  }, [request]);

  async function change(username: string, role: FormDataEntryValue | null) {
    setBusy(true);
    setError("");
    try {
      await request<void>("/members", {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, role }),
      });
      setRows(await request<Member[]>("/members"));
    } catch (error) {
      setError(message(error));
    } finally {
      setBusy(false);
    }
  }

  return <section className="trace-panel workspace-member-panel">
    <h1>Workspace members</h1>
    {error && <p role="alert" className="request-error">{error}</p>}
    <ul className="workspace-member-list">
      {rows.map((row) => <li key={row.username}>
        <span>{row.username} · {row.role}</span>
        {row.role !== "owner" && <button className="request-button secondary" type="button"
          disabled={busy} onClick={() => void change(row.username, null)}>Remove</button>}
      </li>)}
    </ul>
    <form className="workspace-access-form" onSubmit={(event) => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      void change(String(fields.get("username")), fields.get("role"));
    }}>
      <label>Username<input name="username" maxLength={64} required /></label>
      <label>Role<select name="role" defaultValue="member">
        <option value="admin">Admin</option><option value="member">Member</option><option value="viewer">Viewer</option>
      </select></label>
      <button className="request-button primary" disabled={busy}>Save membership</button>
    </form>
  </section>;
}
