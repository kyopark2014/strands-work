import type { AppConfig, Message, StreamEvent, Task, TaskRun } from "./types";
import { uiError, uiLog } from "./debug";

/** macOS file pickers yield NFD Hangul. Uploads store and address NFC. */
function fileWithNfcName(file: File): File {
  const name = file.name.normalize("NFC");
  if (!name || name === file.name) return file;
  return new File([file], name, {
    type: file.type,
    lastModified: file.lastModified,
  });
}


/** Max characters included in SSE token log previews. */
const LOG_PREVIEW_MAX_CHARS = 80;

export interface RagUploadResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  url?: string | null;
  message: string;
  sync?: {
    ingestion_job_id?: string;
    status?: string;
  };
}

export interface RagUploadPresignResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  content_type?: string;
  upload_url: string;
  headers: Record<string, string>;
  expires_in?: number;
  url?: string | null;
}

export interface FileUploadResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  url: string;
  content_type?: string;
}

export interface LoadFileResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  workspace_path: string;
  content_type?: string;
  mount_ready?: boolean;
}

export interface LoadFilePresignResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  workspace_path: string;
  content_type?: string;
  upload_url: string;
  headers: Record<string, string>;
  expires_in?: number;
}


const UPLOAD_MAX_ATTEMPTS = 3;
const UPLOAD_RETRY_BASE_DELAY_MS = 500;

class HttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "HttpError";
    this.status = status;
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isRetryableUploadError(err: unknown): boolean {
  if (err instanceof TypeError) return true; // network / fetch failure
  if (err instanceof HttpError) {
    return err.status === 408 || err.status === 429 || err.status >= 500;
  }
  return false;
}

async function withUploadRetry<T>(operation: () => Promise<T>): Promise<T> {
  let lastError: unknown;
  for (let attempt = 1; attempt <= UPLOAD_MAX_ATTEMPTS; attempt++) {
    try {
      return await operation();
    } catch (err) {
      lastError = err;
      if (attempt >= UPLOAD_MAX_ATTEMPTS || !isRetryableUploadError(err)) {
        throw err;
      }
      const delayMs = UPLOAD_RETRY_BASE_DELAY_MS * 2 ** (attempt - 1);
      uiLog("upload retry", { attempt, delayMs });
      await sleep(delayMs);
    }
  }
  throw lastError;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const method = init?.method ?? "GET";
  uiLog(`api:${method} ${path}`);
  const res = await fetch(path, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
    ...init,
  });
  if (!res.ok) {
    const text = await res.text();
    uiError(`api:${method} ${path} failed`, { status: res.status, body: text });
    let message = text || res.statusText;
    try {
      const parsed = JSON.parse(text) as { detail?: string | { msg?: string }[] };
      if (typeof parsed.detail === "string" && parsed.detail) {
        message = parsed.detail;
      }
    } catch {
      // keep raw text
    }
    throw new Error(message || `Request failed (${res.status}). Please try again.`);
  }
  if (res.status === 204) {
    uiLog(`api:${method} ${path} -> 204`);
    return undefined as T;
  }
  const text = await res.text();
  if (!text) {
    uiLog(`api:${method} ${path} -> empty`);
    return undefined as T;
  }
  const data = JSON.parse(text) as T;
  uiLog(`api:${method} ${path} -> ok`);
  return data;
}


export interface GraphStatus {
  user_id: string;
  exists: boolean;
  path: string | null;
  status: "idle" | "queued" | "running" | "ready" | "error" | "skipped_cooldown" | "disabled" | string;
  enabled?: boolean;
  error?: string | null;
  message?: string | null;
  last_success_at?: string | null;
  cooldown_seconds?: number;
  next_eligible_at?: string | null;
}

export interface WikiStatus {
  wiki_dir: string;
  sources?: string[];
  max_sources?: number;
  exists: boolean;
  path: string | null;
  storage?: string;
  status: "idle" | "queued" | "running" | "ready" | "error" | "unchanged" | string;
  pattern?: GraphPattern | string;
  error?: string | null;
  message?: string | null;
  last_success_at?: string | null;
  pid?: number | null;
  progress?: {
    file?: string | null;
    file_i?: number | null;
    file_n?: number | null;
    page?: number | null;
    page_n?: number | null;
    pct?: number | null;
    aggregated?: boolean | null;
  } | null;
  foundation_model_parser_enabled?: boolean;
  parallel_processing_enabled?: boolean;
  vision_model?: string | null;
}

export interface WikiSourcesConfig {
  wiki_dir: string;
  folders: string[];
  urls: string[];
  max_sources: number;
  foundation_model_parser_enabled?: boolean;
  parallel_processing_enabled?: boolean;
}

export interface WikiUrlIngestResult {
  wiki_dir: string;
  url: string;
  path: string;
  urls: string[];
  folders: string[];
  max_sources: number;
}

export interface WikiRawUploadResult {
  wiki_dir: string;
  raw_dir: string;
  count: number;
  saved: Array<{ name: string; path: string; bytes: number }>;
}

export interface WikiRawPresignResult {
  ok: boolean;
  file_name: string;
  s3_key: string;
  content_type?: string;
  upload_url: string;
  headers: Record<string, string>;
  expires_in?: number;
}

export interface WikiBrowseResult {
  path: string;
  parent: string | null;
  dirs: { name: string; path: string }[];
  shortcuts: { name: string; path: string }[];
}

export interface NotionStatus {
  connected: boolean;
  fresh: boolean;
  expires_at?: number | null;
  updated_at?: string | null;
  write?: boolean;
}

export type GraphPattern = "pattern1" | "pattern2" | "pattern3";

export interface SessionInfo {
  user_id: string;
  knowledge_graph_enabled?: boolean;
  graph_pattern?: GraphPattern | string;
}

export const api = {
  getGraphStatus: () => request<GraphStatus>("/api/graph/status"),
  rebuildGraph: (force = false) =>
    request<GraphStatus>(`/api/graph/rebuild${force ? "?force=1" : ""}`, {
      method: "POST",
    }),
  getWikiStatus: () => request<WikiStatus>("/api/wiki/status"),
  syncWiki: (full = false, model?: string) => {
    const params = new URLSearchParams();
    if (full) params.set("full", "1");
    if (model?.trim()) params.set("model", model.trim());
    const qs = params.toString();
    return request<WikiStatus>(`/api/wiki/sync${qs ? `?${qs}` : ""}`, {
      method: "POST",
    });
  },
  setWikiGraphPattern: (pattern: GraphPattern | string) =>
    request<WikiStatus>("/api/wiki/pattern", {
      method: "PATCH",
      body: JSON.stringify({ pattern }),
    }),
  getWikiSources: () => request<WikiSourcesConfig>("/api/wiki/sources"),
  putWikiSources: (body: {
    folders: string[];
    foundation_model_parser_enabled?: boolean;
    parallel_processing_enabled?: boolean;
  }) =>
    request<WikiSourcesConfig>("/api/wiki/sources", {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  ingestWikiUrl: (url: string) =>
    request<WikiUrlIngestResult>("/api/wiki/urls", {
      method: "POST",
      body: JSON.stringify({ url }),
    }),
  uploadWikiRawFiles: async (files: File[]): Promise<WikiRawUploadResult> => {
    if (!files.length) {
      throw new Error("업로드할 파일이 없습니다.");
    }
    // Presigned PUT: browser → S3 directly (avoids ECS/ALB ~80MB body limits).
    uiLog("wiki:raw upload start", { count: files.length });

    const saved: WikiRawUploadResult["saved"] = [];
    let wikiDir = "";
    let rawDir = "";

    for (const file of files) {
      const presign = await request<WikiRawPresignResult>("/api/wiki/raw/presign", {
        method: "POST",
        body: JSON.stringify({
          file_name: file.name,
          size: file.size,
          content_type: file.type || undefined,
        }),
      });
      if (!presign.upload_url || !presign.s3_key) {
        throw new Error("Presign succeeded but no upload URL was returned");
      }

      uiLog("wiki:raw put start", {
        name: presign.file_name,
        s3_key: presign.s3_key,
        size: file.size,
        host: (() => {
          try {
            return new URL(presign.upload_url).host;
          } catch {
            return "";
          }
        })(),
      });

      const putHeaders = new Headers(presign.headers || {});
      if (!putHeaders.has("Content-Type")) {
        putHeaders.set(
          "Content-Type",
          presign.content_type || "application/octet-stream",
        );
      }
      let putRes: Response;
      try {
        putRes = await fetch(presign.upload_url, {
          method: "PUT",
          body: file,
          headers: putHeaders,
        });
      } catch (err) {
        const detail = err instanceof Error ? err.message : String(err);
        uiError("wiki:raw put network error", { detail });
        throw new Error(`S3 직접 업로드 네트워크 오류: ${detail}`);
      }
      if (!putRes.ok) {
        const text = await putRes.text();
        uiError("wiki:raw put failed", { status: putRes.status, body: text });
        const codeMatch = text.match(/<Code>([^<]+)<\/Code>/i);
        const msgMatch = text.match(/<Message>([^<]+)<\/Message>/i);
        const s3Detail =
          codeMatch || msgMatch
            ? [codeMatch?.[1], msgMatch?.[1]].filter(Boolean).join(": ")
            : "";
        throw new Error(
          s3Detail ||
            text.slice(0, 200) ||
            putRes.statusText ||
            `Direct S3 upload failed (HTTP ${putRes.status})`,
        );
      }

      const part = await request<WikiRawUploadResult>("/api/wiki/raw/complete", {
        method: "POST",
        body: JSON.stringify({
          file_name: presign.file_name,
          s3_key: presign.s3_key,
          size: file.size,
        }),
      });
      wikiDir = part.wiki_dir || wikiDir;
      rawDir = part.raw_dir || rawDir;
      if (part.saved?.length) {
        saved.push(...part.saved);
      }
    }

    const data: WikiRawUploadResult = {
      wiki_dir: wikiDir,
      raw_dir: rawDir,
      saved,
      count: saved.length,
    };
    uiLog("wiki:raw upload complete", data);
    return data;
  },
  browseWikiSources: (path?: string) => {
    const q = path ? `?path=${encodeURIComponent(path)}` : "";
    return request<WikiBrowseResult>(`/api/wiki/browse${q}`);
  },
  getSession: () => request<SessionInfo | null>("/api/session"),
  getNotionStatus: () => request<NotionStatus>("/api/session/notion"),
  getOAuthMcpAuthorizeUrl: (provider: "notion", write = false) =>
    request<{ url: string; manual?: boolean }>(
      `/api/session/${provider}/authorize${write ? "?write=true" : ""}`,
    ),
  disconnectOAuthMcp: (provider: "notion") =>
    request<void>(`/api/session/${provider}`, { method: "DELETE" }),
  login: (username: string, password: string) =>
    request<SessionInfo>("/api/session/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  clearSession: () => request<void>("/api/session", { method: "DELETE" }),
  patchSessionSettings: (body: {
    knowledge_graph_enabled?: boolean;
    graph_pattern?: GraphPattern | string;
  }) =>
    request<SessionInfo>("/api/session/settings", {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  getConfig: () => request<AppConfig>("/api/config"),
  listTasks: () => request<{ tasks: Task[] }>("/api/tasks"),
  searchTasks: (query: string, limit = 50) =>
    request<{ tasks: Task[] }>(
      `/api/tasks/search?q=${encodeURIComponent(query)}&limit=${limit}`,
    ),
  createTask: (body: Partial<Task>) =>
    request<Task>("/api/tasks", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getTask: (id: string) => request<Task>(`/api/tasks/${id}`),
  patchTask: (id: string, body: Partial<Task>) =>
    request<Task>(`/api/tasks/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteTask: (id: string) =>
    request<{ ok: boolean }>(`/api/tasks/${id}`, { method: "DELETE" }),
  getMessages: (id: string) =>
    request<{ messages: Message[] }>(`/api/tasks/${id}/messages`),
  getTaskRun: (id: string) => request<TaskRun>(`/api/tasks/${id}/run`),
  cancelTaskRun: (id: string) =>
    request<{ ok: boolean; task_id: string; cancelled: boolean }>(
      `/api/tasks/${id}/cancel`,
      { method: "POST" },
    ),
  addMessage: (
    id: string,
    body: {
      role?: "assistant" | "user";
      content: string;
      images?: string[];
      tool_events?: Message["tool_events"];
    },
  ) =>
    request<Message>(`/api/tasks/${id}/messages`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  uploadToRag: async (
    file: File,
    options?: { sync?: boolean },
  ): Promise<RagUploadResult> => {
    // Presigned PUT: browser → S3 directly (avoids ECS/ALB ~80MB body limits).
    const sync = options?.sync !== false;
    uiLog("rag:upload start", { name: file.name, size: file.size, sync });

    const presign = await request<RagUploadPresignResult>("/api/rag/upload/presign", {
      method: "POST",
      body: JSON.stringify({
        file_name: file.name,
        size: file.size,
        content_type: file.type || undefined,
      }),
    });
    if (!presign.upload_url || !presign.s3_key) {
      throw new Error("Presign succeeded but no upload URL was returned");
    }

    uiLog("rag:upload put start", {
      name: presign.file_name,
      s3_key: presign.s3_key,
      size: file.size,
      host: (() => {
        try {
          return new URL(presign.upload_url).host;
        } catch {
          return "";
        }
      })(),
    });

    const putHeaders = new Headers(presign.headers || {});
    if (!putHeaders.has("Content-Type")) {
      putHeaders.set(
        "Content-Type",
        presign.content_type || "application/octet-stream",
      );
    }
    let putRes: Response;
    try {
      putRes = await fetch(presign.upload_url, {
        method: "PUT",
        body: file,
        headers: putHeaders,
      });
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      uiError("rag:upload put network error", { detail });
      throw new Error(`S3 직접 업로드 네트워크 오류: ${detail}`);
    }
    if (!putRes.ok) {
      const text = await putRes.text();
      uiError("rag:upload put failed", { status: putRes.status, body: text });
      const codeMatch = text.match(/<Code>([^<]+)<\/Code>/i);
      const msgMatch = text.match(/<Message>([^<]+)<\/Message>/i);
      const s3Detail =
        codeMatch || msgMatch
          ? [codeMatch?.[1], msgMatch?.[1]].filter(Boolean).join(": ")
          : "";
      throw new Error(
        s3Detail ||
          text.slice(0, 200) ||
          putRes.statusText ||
          `Direct S3 upload failed (HTTP ${putRes.status})`,
      );
    }

    const data = await request<RagUploadResult>("/api/rag/upload/complete", {
      method: "POST",
      body: JSON.stringify({
        file_name: presign.file_name,
        s3_key: presign.s3_key,
        size: file.size,
        sync,
      }),
    });
    uiLog("rag:upload complete", data);
    return data;
  },
  uploadFile: async (file: File): Promise<FileUploadResult> => {
    uiLog("file:upload start", { name: file.name, size: file.size, type: file.type });
    return withUploadRetry(async () => {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/api/files/upload", {
        method: "POST",
        credentials: "include",
        body: form,
      });
      if (!res.ok) {
        const text = await res.text();
        uiError("file:upload failed", { status: res.status, body: text });
        throw new HttpError(res.status, "File upload failed. Please try again.");
      }
      const data = (await res.json()) as FileUploadResult;
      if (!data.url) {
        throw new Error("Upload succeeded but no URL was returned");
      }
      uiLog("file:upload complete", data);
      return data;
    });
  },
  loadFile: async (file: File): Promise<LoadFileResult> => {
    file = fileWithNfcName(file);
    // Presigned PUT: browser → S3 directly (avoids ECS/ALB ~80MB body limits).
    uiLog("file:load start", { name: file.name, size: file.size, type: file.type });

    const presign = await request<LoadFilePresignResult>("/api/files/load/presign", {
      method: "POST",
      body: JSON.stringify({
        file_name: file.name,
        size: file.size,
        content_type: file.type || undefined,
      }),
    });
    if (!presign.upload_url || !presign.s3_key) {
      throw new Error("Presign succeeded but no upload URL was returned");
    }

    uiLog("file:load put start", {
      name: presign.file_name,
      s3_key: presign.s3_key,
      size: file.size,
      host: (() => {
        try {
          return new URL(presign.upload_url).host;
        } catch {
          return "";
        }
      })(),
    });
    const putHeaders = new Headers(presign.headers || {});
    if (!putHeaders.has("Content-Type")) {
      putHeaders.set("Content-Type", presign.content_type || "application/octet-stream");
    }
    let putRes: Response;
    try {
      putRes = await fetch(presign.upload_url, {
        method: "PUT",
        body: file,
        headers: putHeaders,
      });
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      uiError("file:load put network error", { detail });
      throw new Error(`S3 직접 업로드 네트워크 오류: ${detail}`);
    }
    if (!putRes.ok) {
      const text = await putRes.text();
      uiError("file:load put failed", { status: putRes.status, body: text });
      const codeMatch = text.match(/<Code>([^<]+)<\/Code>/i);
      const msgMatch = text.match(/<Message>([^<]+)<\/Message>/i);
      const s3Detail =
        codeMatch || msgMatch
          ? [codeMatch?.[1], msgMatch?.[1]].filter(Boolean).join(": ")
          : "";
      throw new Error(
        s3Detail ||
          text.slice(0, 200) ||
          putRes.statusText ||
          `Direct S3 upload failed (HTTP ${putRes.status})`,
      );
    }

    const data = await request<LoadFileResult>("/api/files/load/complete", {
      method: "POST",
      body: JSON.stringify({
        file_name: presign.file_name,
        s3_key: presign.s3_key,
        size: file.size,
      }),
    });
    if (!data.workspace_path) {
      throw new Error("Load succeeded but no workspace path was returned");
    }
    uiLog("file:load complete", data);
    return data;
  },
  streamChat: async function* (
    taskId: string,
    prompt: string,
    files: string[] = [],
    signal?: AbortSignal,
  ): AsyncGenerator<StreamEvent> {
    uiLog("chat:stream start", { taskId, prompt, files });
    const res = await fetch(`/api/tasks/${taskId}/chat`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt, files }),
      signal,
    });
    if (!res.ok || !res.body) {
      const body = await res.text();
      uiError("chat:stream request failed", { status: res.status, body });
      throw new Error("Chat request failed. Please try again.");
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let eventCount = 0;

    try {
      while (true) {
        if (signal?.aborted) {
          throw new DOMException("Aborted", "AbortError");
        }
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split("\n\n");
        buffer = parts.pop() ?? "";
        for (const part of parts) {
          const line = part
            .split("\n")
            .find((l) => l.startsWith("data:"));
          if (!line) continue;
          const payload = line.slice(5).trim();
          if (!payload) continue;
          const event = JSON.parse(payload) as StreamEvent;
          eventCount += 1;
          if (event.type === "token") {
            const text = event.data ?? "";
            uiLog("chat:sse token", {
              chars: text.length,
              preview: text.slice(0, LOG_PREVIEW_MAX_CHARS),
            });
          } else if (event.type === "error") {
            uiError("chat:sse error", event);
          } else {
            uiLog(`chat:sse ${event.type}`, event);
          }
          yield event;
        }
      }
    } catch (err) {
      try {
        await reader.cancel();
      } catch {
        /* ignore cancel errors */
      }
      throw err;
    }

    uiLog("chat:stream end", { taskId, eventCount });
  },
  listSchedules: (taskId?: string) => {
    const qs = taskId ? `?task_id=${encodeURIComponent(taskId)}` : "";
    return request<{ ok: boolean; jobs: ScheduleJob[] }>(`/api/schedules${qs}`);
  },
  deleteSchedule: (jobId: string) =>
    request<{ ok: boolean; job_id: string }>(
      `/api/schedules/${encodeURIComponent(jobId)}`,
      { method: "DELETE" },
    ),

};

export interface ScheduleJob {
  job_id: string;
  user_id?: string;
  task_id: string;
  runtime_session_id?: string;
  prompt: string;
  title?: string;
  schedule_expression: string;
  timezone?: string;
  enabled?: boolean;
  schedule_name?: string;
  schedule_arn?: string;
  created_at?: string;
  updated_at?: string;
  last_run_at?: string;
  last_run_status?: string;
  last_error?: string;
}

