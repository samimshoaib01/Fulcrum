import { createContext, useContext } from "react";
import type { request } from "./api";

export type Role = "owner" | "admin" | "member" | "viewer";
export type Workspace = { id: string; name: string; role: Role; demo?: boolean };

type WorkspaceApi = {
  workspace: Workspace;
  request: typeof request;
  url: (path: string) => string;
};

export const WorkspaceContext = createContext<WorkspaceApi | null>(null);

export function useWorkspaceApi() {
  const context = useContext(WorkspaceContext);
  if (!context) throw new Error("Select a workspace first.");
  return context;
}
