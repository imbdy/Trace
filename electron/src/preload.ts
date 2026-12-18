// Trace preload bridge: the ONLY API the renderer sees. Neo-shaped channels
// (resize/hide) plus Trace investigation channels. No Node, no Electron, no
// backend URLs, no model access in the renderer.
import { contextBridge, ipcRenderer, IpcRendererEvent } from "electron";

export interface TraceBridge {
  resize: (w: number, h: number) => void;
  move: (action: "start" | "move" | "end" | "reset") => void;
  project: (action?: "pick" | "clear") => Promise<string>;
  hide: () => void;
  submit: (text: string, opts?: Record<string, unknown>) => Promise<{ ok: boolean; id?: string; reason?: string }>;
  followUp: (parentId: string, text: string) => Promise<{ ok: boolean; id?: string; reason?: string }>;
  chat: (message: string, history?: { role: string; content: string }[]) =>
    Promise<{ ok: boolean; reply?: string; reason?: string; error?: string }>;
  getProviderConfig: () => Promise<Record<string, unknown>>;
  configureProvider: (config: { provider: string; model: string; api_base?: string; api_key?: string }) =>
    Promise<Record<string, unknown>>;
  testProviderConnection: (config?: { provider?: string; model?: string; api_base?: string; api_key?: string }) =>
    Promise<Record<string, unknown>>;
  listModels: (config?: { provider?: string; api_base?: string; api_key?: string }) =>
    Promise<Record<string, unknown>>;
  cancel: () => Promise<{ ok: boolean }>;
  applyFix: (id: string, dryRun?: boolean) => Promise<Record<string, unknown>>;
  showComposer: () => void;
  onCompose: (cb: () => void) => void;
  onReading: (cb: () => void) => void;
  onForget: (cb: (id: string) => void) => void;
  showResults: () => Promise<{ ok: boolean }>;
  current: () => Promise<{ id: string | null }>;
  history: (query?: string, limit?: number) => Promise<Record<string, unknown>[] | null>;
  showHistory: (id: string) => Promise<{ ok: boolean; reason?: string }>;
  deleteHistory: (id: string) => Promise<{ ok: boolean; reason?: string; error?: string }>;
  clearHistory: () => Promise<{ ok: boolean; removed?: number; reason?: string; error?: string }>;
  openFile: (path: string, line?: number, investigationId?: string) => Promise<Record<string, unknown>>;
  saveReport: (status: unknown) => Promise<{ ok: boolean; path?: string; reason?: string; error?: string }>;
  onStage: (cb: (ev: { investigation_id?: string; stage: string; message: string; progress: number }) => void) => void;
  onReport: (cb: (status: unknown) => void) => void;
  onBackend: (cb: (info: { ok: boolean; message: string }) => void) => void;
}

const api: TraceBridge = {
  resize: (w, h) => ipcRenderer.send("trace:resize", w, h),
  move: (action) => ipcRenderer.send("trace:move", action),
  project: (action) => ipcRenderer.invoke("trace:project", action),
  hide: () => ipcRenderer.send("trace:hide"),
  submit: (text, opts) => ipcRenderer.invoke("trace:submit", text, opts ?? {}),
  followUp: (parentId, text) => ipcRenderer.invoke("trace:follow-up", parentId, text),
  chat: (message, history) => ipcRenderer.invoke("trace:chat", message, history ?? []),
  getProviderConfig: () => ipcRenderer.invoke("trace:get-provider-config"),
  configureProvider: (config) => ipcRenderer.invoke("trace:configure-provider", config),
  testProviderConnection: (config) => ipcRenderer.invoke("trace:test-connection", config ?? {}),
  listModels: (config) => ipcRenderer.invoke("trace:list-models", config ?? {}),
  cancel: () => ipcRenderer.invoke("trace:cancel"),
  applyFix: (id, dryRun) => ipcRenderer.invoke("trace:apply-fix", id, !!dryRun),
  showComposer: () => ipcRenderer.send("trace:compose"),
  onCompose: (cb) => ipcRenderer.on("trace:compose", () => cb()),
  onReading: (cb) => ipcRenderer.on("trace:reading", () => cb()),
  onForget: (cb) => ipcRenderer.on("trace:forget", (_e, id: string) => cb(id)),
  showResults: () => ipcRenderer.invoke("trace:show-results"),
  current: () => ipcRenderer.invoke("trace:current"),
  history: (query, limit) => ipcRenderer.invoke("trace:history", query ?? "", typeof limit === "number" ? limit : undefined),
  showHistory: (id) => ipcRenderer.invoke("trace:show-history", id),
  deleteHistory: (id) => ipcRenderer.invoke("trace:delete-history", id),
  clearHistory: () => ipcRenderer.invoke("trace:clear-history"),
  openFile: (path, line, investigationId) => ipcRenderer.invoke("trace:open-file", path, line, investigationId),
  saveReport: (status) => ipcRenderer.invoke("trace:save-report", status),
  onStage: (cb) => ipcRenderer.on("trace:stage", (_e: IpcRendererEvent, ev) => cb(ev)),
  onReport: (cb) => ipcRenderer.on("trace:report", (_e: IpcRendererEvent, st) => cb(st)),
  onBackend: (cb) => ipcRenderer.on("trace:backend", (_e: IpcRendererEvent, info) => cb(info)),
};

contextBridge.exposeInMainWorld("trace", api);
