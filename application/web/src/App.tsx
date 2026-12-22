import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { uiError, uiLog } from "./debug";
import { formatBrandTitle } from "./formatBrandTitle";
import { useChatStream } from "./hooks/useChatStream";
import { appDataService } from "./services/appDataService";
import {
  applyPatchToConfigDefaults,
  applyTaskTitleFromPrompt,
  buildDraftTask,
  buildNewTaskDefaults,
  mostRecentlyUpdatedTask,
  sortTasks,
} from "./services/taskService";
import {
  applyRunDraftToMessages,
  buildDisplayPrompt,
  buildOptimisticUserMessage,
  buildPendingAssistantMessage,
  buildRagUploadNotice,
  shouldAppendAssistantMessage,
  stabilizeMessageKeys,
} from "./services/messageService";
import type { AppConfig, Message, Task } from "./types";
import { hasAuthenticatedConfig } from "./types";
import { Sidebar } from "./components/Sidebar";
import { ChatThread } from "./components/ChatThread";
import { ChatInput } from "./components/ChatInput";
import { UserIdModal } from "./components/UserIdModal";
import { api } from "./api";
import {
  SIDEBAR_W_DEFAULT,
  clampSidebarWidth,
  getSidebarCollapsed,
  getSidebarWidth,
  setSidebarCollapsed as persistSidebarCollapsed,
  setSidebarWidth as persistSidebarWidth,
} from "./sidebarSettings";

type DrawerKind =
  | "skill"
  | "mcp"
  | "strands"
  | "model"
  | "appearance"
  | "knowledge"
  | null;

type QueuedMessage = {
  id: string;
  text: string;
  files: string[];
};

const MOBILE_BREAKPOINT_PX = 768;

const BOOT_ERROR_MESSAGE =
  "Failed to load application configuration. Please try again.";
const LOGIN_ERROR_MESSAGE =
  "Login failed. Please check your credentials and try again.";
const TASK_ERROR_MESSAGE =
  "Task operation failed. Please try again.";
const CHAT_ERROR_MESSAGE =
  "Failed to send message. Please try again.";
const LOAD_MESSAGES_ERROR_MESSAGE =
  "Failed to load messages. Please try again.";
/** Poll interval while waiting for a background agent after refresh. */
const RUN_RECOVERY_POLL_MS = 2500;
/** Stop polling after this many attempts (~50 min at 2.5s). */
const RUN_RECOVERY_MAX_ATTEMPTS = 1200;

export default function App() {
  const [userId, setUserId] = useState<string | null>(null);
  const [knowledgeGraphEnabled, setKnowledgeGraphEnabled] = useState(true);
  const [authReady, setAuthReady] = useState(false);
  const [bootError, setBootError] = useState<string | null>(null);
  const [loginLoading, setLoginLoading] = useState(false);
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [messagesLoading, setMessagesLoading] = useState(false);
  const [tasksReady, setTasksReady] = useState(false);
  const [drawer, setDrawer] = useState<DrawerKind>(null);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => getSidebarCollapsed());
  const [isMobileViewport, setIsMobileViewport] = useState(
    () => window.innerWidth <= MOBILE_BREAKPOINT_PX,
  );
  const [sidebarWidth, setSidebarWidth] = useState(() => getSidebarWidth());
  const [sidebarResizing, setSidebarResizing] = useState(false);
  const sidebarWidthRef = useRef(sidebarWidth);
  sidebarWidthRef.current = sidebarWidth;
  const [queuedByTaskId, setQueuedByTaskId] = useState<
    Record<string, QueuedMessage[]>
  >({});
  const [queuePausedByTaskId, setQueuePausedByTaskId] = useState<
    Record<string, boolean>
  >({});
  /** True while polling /run after refresh when messages end on user. */
  const [recoveringTaskId, setRecoveringTaskId] = useState<string | null>(null);
  /** Stops re-polling a draft once /run says the agent is no longer active. */
  const [recoverySettledKey, setRecoverySettledKey] = useState<string | null>(null);
  const { getStreamForTask, sendMessage, stopMessage } = useChatStream();
  // Survives React Strict Mode remount so empty-list bootstrap creates only one task.
  const creatingTaskRef = useRef<Promise<Task> | null>(null);
  const skipNextMessageLoadRef = useRef(false);
  const loadingTaskIdRef = useRef<string | null>(null);
  const tasksBootstrappedForUserRef = useRef<string | null>(null);
  const activeTaskIdRef = useRef<string | null>(null);
  const queuedByTaskIdRef = useRef(queuedByTaskId);
  const pendingSteerRef = useRef<{
    taskId: string;
    text: string;
    files: string[];
  } | null>(null);

  const selectedTask = tasks.find((t) => t.id === activeTaskId) ?? null;
  const isComposingNewTask = tasksReady && activeTaskId === null && hasAuthenticatedConfig(config);
  const draftTask = useMemo(
    () => (isComposingNewTask && config ? buildDraftTask(config) : null),
    [
      isComposingNewTask,
      config,
      config?.default_model,
      config?.default_skills,
      config?.default_mcp_servers,
      config?.default_guardrail_enabled,
      config?.default_memory_enabled,
      config?.default_strands_tools,
    ],
  );
  const activeTask = selectedTask ?? draftTask;
  const activeStream = getStreamForTask(activeTaskId);
  const lastMessage = messages[messages.length - 1];
  const recoveryKey = lastMessage
    ? `${activeTaskId}:${lastMessage.id}:${lastMessage.status ?? "complete"}:${lastMessage.content.length}:${lastMessage.tool_events?.length ?? 0}`
    : "";
  const needsRecovery =
    Boolean(activeTaskId) &&
    !activeStream.streaming &&
    (lastMessage?.role === "user" || lastMessage?.status === "streaming") &&
    recoverySettledKey !== recoveryKey;
  const isRecovering =
    Boolean(activeTaskId) && recoveringTaskId === activeTaskId;
  const showWaiting = activeStream.streaming || isRecovering;
  const activeQueuedMessages = activeTaskId
    ? (queuedByTaskId[activeTaskId] ?? [])
    : [];
  const activeQueuePaused = Boolean(
    activeTaskId && queuePausedByTaskId[activeTaskId],
  );

  useEffect(() => {
    activeTaskIdRef.current = activeTaskId;
  }, [activeTaskId]);

  useEffect(() => {
    queuedByTaskIdRef.current = queuedByTaskId;
  }, [queuedByTaskId]);

  const loadMessages = useCallback(async (taskId: string) => {
    uiLog("messages:load start", { taskId });
    const rows = await appDataService.getMessages(taskId);
    uiLog("messages:load complete", { taskId, count: rows.length, roles: rows.map((m) => m.role) });
    setMessages((prev) => stabilizeMessageKeys(prev, rows));
    return rows;
  }, []);

  const refreshTasks = useCallback(async () => {
    const rows = await appDataService.listTasksSorted(sortTasks);
    setTasks(rows);
    return rows;
  }, []);

  const refreshConfig = useCallback(async () => {
    const latest = await api.getConfig();
    setConfig(latest);
    return latest;
  }, []);

  /** After refresh: poll until a streaming draft is finished or the agent is gone. */
  useEffect(() => {
    if (!activeTaskId) {
      setRecoveringTaskId(null);
      return;
    }
    if (!needsRecovery) {
      setRecoveringTaskId((prev) => (prev === activeTaskId ? null : prev));
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let attempts = 0;
    const taskId = activeTaskId;
    const settledKey = recoveryKey;

    setRecoveringTaskId(taskId);
    uiLog("run:recovery start", { taskId });

    function finishRecovery() {
      if (!cancelled && activeTaskIdRef.current === taskId) {
        setRecoverySettledKey(settledKey);
        setRecoveringTaskId((prev) => (prev === taskId ? null : prev));
      }
    }

    async function poll() {
      if (cancelled || activeTaskIdRef.current !== taskId) return;
      attempts += 1;
      try {
        const run = await appDataService.getTaskRun(taskId);
        if (cancelled || activeTaskIdRef.current !== taskId) return;

        if (run.status === "running") {
          // Avoid re-downloading the full transcript every poll; /run already
          // carries the live draft + tool_events.
          setMessages((prev) => applyRunDraftToMessages(prev, taskId, run));
        } else if (
          run.status === "done" ||
          run.status === "error" ||
          run.status === "idle" ||
          run.hydrated
        ) {
          uiLog("run:recovery complete", {
            taskId,
            status: run.status,
            source: run.source,
            hydrated: run.hydrated,
          });
          await loadMessages(taskId);
          finishRecovery();
          return;
        } else if (run.status === "pending") {
          // Last message is user and no live registry — abandoned / not running.
          uiLog("run:recovery pending (idle)", { taskId, attempts });
          finishRecovery();
          return;
        }

        if (attempts >= RUN_RECOVERY_MAX_ATTEMPTS) {
          uiLog("run:recovery timeout", { taskId, attempts });
          finishRecovery();
          return;
        }
      } catch (err) {
        uiError("run:recovery poll failed", err);
        if (attempts >= 5) {
          finishRecovery();
          return;
        }
      }

      timer = setTimeout(poll, RUN_RECOVERY_POLL_MS);
    }

    // Delay first poll so an in-flight sendMessage can mark streaming
    // before we treat a freshly appended user bubble as abandoned.
    timer = setTimeout(poll, RUN_RECOVERY_POLL_MS);

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [activeTaskId, needsRecovery, loadMessages, recoveryKey]);

  useEffect(() => {
    (async () => {
      try {
        const boot = await appDataService.loadBootState();
        setConfig(boot.config);
        if (boot.userId) {
          setUserId(boot.userId);
          setKnowledgeGraphEnabled(boot.knowledgeGraphEnabled);
        }
      } catch (err) {
        uiError("boot failed", err);
        setBootError(BOOT_ERROR_MESSAGE);
      } finally {
        setAuthReady(true);
      }
    })();
  }, []);

  useEffect(() => {
    if (!config?.projectName || !userId) return;
    document.title = formatBrandTitle(config.projectName, userId);
  }, [config?.projectName, userId]);

  useEffect(() => {
    if (!userId || !hasAuthenticatedConfig(config)) return;
    if (tasksBootstrappedForUserRef.current === userId) return;

    let cancelled = false;

    (async () => {
      const rows = await refreshTasks();
      if (cancelled) return;

      if (rows.length === 0) {
        setActiveTaskId(null);
        setMessages([]);
        setMessagesLoading(false);
      } else {
        const latest = mostRecentlyUpdatedTask(rows)!;
        setMessages([]);
        setMessagesLoading(true);
        loadingTaskIdRef.current = latest.id;
        setActiveTaskId(latest.id);
      }
      if (!cancelled) {
        tasksBootstrappedForUserRef.current = userId;
        setTasksReady(true);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [userId, config, refreshTasks, loadMessages]);

  useEffect(() => {
    if (!activeTaskId) {
      setMessagesLoading(false);
      return;
    }
    if (skipNextMessageLoadRef.current) {
      skipNextMessageLoadRef.current = false;
      setMessagesLoading(false);
      return;
    }

    const taskId = activeTaskId;
    loadingTaskIdRef.current = taskId;
    setMessagesLoading(true);
    setMessages([]);

    let cancelled = false;
    (async () => {
      try {
        await loadMessages(taskId);
      } catch (err) {
        if (!cancelled) {
          uiError("task:select failed", err);
          setBootError(LOAD_MESSAGES_ERROR_MESSAGE);
        }
      } finally {
        if (!cancelled && loadingTaskIdRef.current === taskId) {
          setMessagesLoading(false);
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [activeTaskId, loadMessages]);

  useEffect(() => {
    if (!sidebarOpen) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setSidebarOpen(false);
    }
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.body.style.overflow = "";
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [sidebarOpen]);

  useEffect(() => {
    function onResize() {
      const mobile = window.innerWidth <= MOBILE_BREAKPOINT_PX;
      setIsMobileViewport(mobile);
      if (!mobile) setSidebarOpen(false);
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const onSidebarResizeStart = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const startX = e.clientX;
    const startW = sidebarWidthRef.current;
    setSidebarResizing(true);
    document.body.classList.add("is-resizing-sidebar");

    const onMove = (ev: PointerEvent) => {
      const next = clampSidebarWidth(startW + (ev.clientX - startX));
      sidebarWidthRef.current = next;
      setSidebarWidth(next);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      document.body.classList.remove("is-resizing-sidebar");
      setSidebarResizing(false);
      persistSidebarWidth(sidebarWidthRef.current);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  }, []);

  const onSidebarResizeReset = useCallback(() => {
    setSidebarWidth(SIDEBAR_W_DEFAULT);
    persistSidebarWidth(SIDEBAR_W_DEFAULT);
  }, []);

  const hideDesktopSidebar = useCallback(() => {
    setSidebarCollapsed(true);
    persistSidebarCollapsed(true);
  }, []);

  const showDesktopSidebar = useCallback(() => {
    setSidebarCollapsed(false);
    persistSidebarCollapsed(false);
  }, []);

  const handleMenuClick = useCallback(() => {
    if (window.innerWidth > MOBILE_BREAKPOINT_PX) {
      showDesktopSidebar();
      return;
    }
    setSidebarOpen(true);
  }, [showDesktopSidebar]);

  async function handleLogin(username: string, password: string) {
    setBootError(null);
    setLoginLoading(true);
    try {
      const session = await appDataService.login(username, password);
      await refreshConfig();
      setUserId(session.user_id.trim());
      setKnowledgeGraphEnabled(session.knowledge_graph_enabled ?? true);
    } catch (err) {
      uiError("login failed", err);
      setBootError(LOGIN_ERROR_MESSAGE);
    } finally {
      setLoginLoading(false);
    }
  }

  async function handleLogout() {
    setBootError(null);
    const projectName = config?.projectName;
    try {
      await appDataService.logout();
    } catch (err) {
      uiError("logout failed", err);
    }
    tasksBootstrappedForUserRef.current = null;
    creatingTaskRef.current = null;
    setUserId(null);
    setKnowledgeGraphEnabled(true);
    setTasks([]);
    setActiveTaskId(null);
    setMessages([]);
    setQueuedByTaskId({});
    setQueuePausedByTaskId({});
    pendingSteerRef.current = null;
    setDrawer(null);
    try {
      await refreshConfig();
    } catch (err) {
      uiError("config refresh after logout failed", err);
      setConfig((prev) => (prev ? { projectName: prev.projectName } : null));
    }
    if (projectName) {
      document.title = formatBrandTitle(projectName);
    }
  }

  function handleNewTask() {
    if (!config) return;
    loadingTaskIdRef.current = null;
    setMessagesLoading(false);
    setActiveTaskId(null);
    setMessages([]);
    setDrawer(null);
  }

  function handleSelectTask(id: string) {
    if (!tasks.some((task) => task.id === id)) {
      void api
        .getTask(id)
        .then((task) => {
          setTasks((prev) =>
            sortTasks([task, ...prev.filter((row) => row.id !== id)]),
          );
        })
        .catch((err) => {
          uiError("task:select failed", err);
        });
    }
    setActiveTaskId(id);
    setSidebarOpen(false);
  }

  async function handlePatchTask(taskId: string, patch: Partial<Task>) {
    if (!taskId) {
      setConfig((prev) =>
        prev ? applyPatchToConfigDefaults(prev, patch) : prev,
      );
      const proxy = mostRecentlyUpdatedTask(tasks);
      if (proxy) {
        await handlePatchTask(proxy.id, patch);
      }
      return;
    }

    // Model / Guardrail / Memory apply to every task for this user.
    const globalFields: Partial<
      Pick<Task, "model_name" | "guardrail_enabled" | "memory_enabled">
    > = {};
    if (patch.model_name !== undefined) {
      globalFields.model_name = patch.model_name;
    }
    if (patch.guardrail_enabled !== undefined) {
      globalFields.guardrail_enabled = patch.guardrail_enabled;
    }
    if (patch.memory_enabled !== undefined) {
      globalFields.memory_enabled = patch.memory_enabled;
    }
    const applyGlobal = Object.keys(globalFields).length > 0;

    // Optimistic update: checkbox is controlled by task state, so without this
    // the UI snaps back to the old value until the PATCH round-trip finishes.
    setTasks((prev) =>
      sortTasks(
        prev.map((t) => {
          if (t.id === taskId) {
            return { ...t, ...patch, ...(applyGlobal ? globalFields : {}) };
          }
          return applyGlobal ? { ...t, ...globalFields } : t;
        }),
      ),
    );

    try {
      const updated = await appDataService.patchTask(taskId, patch);
      setTasks((prev) =>
        sortTasks(
          prev.map((t) => {
            if (t.id === updated.id) {
              return applyGlobal ? { ...updated, ...globalFields } : updated;
            }
            return applyGlobal ? { ...t, ...globalFields } : t;
          }),
        ),
      );
      // Keep config defaults in sync with settings.json (server persists on patch).
      if (
        applyGlobal ||
        patch.skills !== undefined ||
        patch.mcp_servers !== undefined
      ) {
        setConfig((prev) =>
          prev
            ? {
                ...prev,
                ...(globalFields.model_name !== undefined
                  ? { default_model: globalFields.model_name }
                  : {}),
                ...(globalFields.guardrail_enabled !== undefined
                  ? {
                      default_guardrail_enabled:
                        globalFields.guardrail_enabled,
                    }
                  : {}),
                ...(globalFields.memory_enabled !== undefined
                  ? { default_memory_enabled: globalFields.memory_enabled }
                  : {}),
                ...(patch.skills !== undefined
                  ? { default_skills: updated.skills }
                  : {}),
                ...(patch.mcp_servers !== undefined
                  ? { default_mcp_servers: updated.mcp_servers }
                  : {}),
              }
            : prev,
        );
      }
    } catch (err) {
      uiError("task:patch failed", err);
      try {
        await refreshTasks();
      } catch (refreshErr) {
        uiError("task:refresh after patch failed", refreshErr);
      }
      setBootError(TASK_ERROR_MESSAGE);
    }
  }

  function handleRemoveQueued(queueId: string) {
    if (!activeTaskId) return;
    const taskId = activeTaskId;
    const nextList = (queuedByTaskIdRef.current[taskId] ?? []).filter(
      (item) => item.id !== queueId,
    );
    const next = { ...queuedByTaskIdRef.current, [taskId]: nextList };
    queuedByTaskIdRef.current = next;
    setQueuedByTaskId(next);
    if (nextList.length === 0) {
      clearQueuePaused(taskId);
    }
  }

  function clearQueuePaused(taskId: string) {
    setQueuePausedByTaskId((prev) => {
      if (!prev[taskId]) return prev;
      const next = { ...prev };
      delete next[taskId];
      return next;
    });
  }

  function handleStop() {
    if (!activeTaskId) return;
    stopMessage(activeTaskId);
  }

  async function handleResumeQueue() {
    if (!activeTaskId) return;
    const taskId = activeTaskId;
    if (getStreamForTask(taskId).streaming) return;
    clearQueuePaused(taskId);
    await drainQueue(taskId);
  }

  /** Stop the active reply (if any) and send this queued message immediately. */
  async function handleSteerQueued(queueId: string) {
    if (!activeTaskId) return;
    const taskId = activeTaskId;
    const queue = queuedByTaskIdRef.current[taskId] ?? [];
    const item = queue.find((entry) => entry.id === queueId);
    if (!item) return;

    const rest = queue.filter((entry) => entry.id !== queueId);
    const updated = { ...queuedByTaskIdRef.current, [taskId]: rest };
    queuedByTaskIdRef.current = updated;
    setQueuedByTaskId(updated);
    clearQueuePaused(taskId);
    uiLog("chat:queue steer", { taskId, queueId });

    if (getStreamForTask(taskId).streaming) {
      pendingSteerRef.current = {
        taskId,
        text: item.text,
        files: item.files,
      };
      stopMessage(taskId);
      return;
    }

    await dispatchSend(taskId, item.text, item.files);
  }

  async function handleDeleteTask(taskId: string) {
    try {
      await appDataService.deleteTask(taskId);
      setQueuedByTaskId((prev) => {
        if (!(taskId in prev)) return prev;
        const next = { ...prev };
        delete next[taskId];
        queuedByTaskIdRef.current = next;
        return next;
      });
      setQueuePausedByTaskId((prev) => {
        if (!prev[taskId]) return prev;
        const next = { ...prev };
        delete next[taskId];
        return next;
      });
      const rows = await refreshTasks();
      if (activeTaskId !== taskId) return;
      if (rows.length > 0) {
        const latest = mostRecentlyUpdatedTask(rows)!;
        loadingTaskIdRef.current = latest.id;
        setMessages([]);
        setMessagesLoading(true);
        setActiveTaskId(latest.id);
        return;
      }
      loadingTaskIdRef.current = null;
      setMessagesLoading(false);
      setActiveTaskId(null);
      setMessages([]);
} catch (err) {
      uiError("task:delete failed", err);
      setBootError(TASK_ERROR_MESSAGE);
    }
  }

  async function handleRagUploadComplete(message: string) {
    if (!activeTaskId) return;
    setMessages((prev) => [...prev, buildRagUploadNotice(activeTaskId, message)]);
  }


  async function dispatchSend(
    taskId: string,
    prompt: string,
    files: string[] = [],
  ) {
    const displayPrompt = buildDisplayPrompt(prompt, files);
    uiLog("chat:handleSend", { taskId, prompt: displayPrompt, files });
    if (activeTaskIdRef.current === taskId) {
      setMessages((prev) => [
        ...prev,
        buildOptimisticUserMessage(taskId, displayPrompt, files),
      ]);
    }
    setTasks((prev) => applyTaskTitleFromPrompt(prev, taskId, displayPrompt));

    try {
      await sendMessage(
        taskId,
        displayPrompt,
        async (final) => {
          // Only update the open thread if the user is still viewing this task.
          if (activeTaskIdRef.current === taskId) {
            if (shouldAppendAssistantMessage(final)) {
              setMessages((prev) => [
                ...prev,
                buildPendingAssistantMessage(
                  taskId,
                  final!.content,
                  final!.images,
                  final!.tool_events,
                ),
              ]);
            }
            // Keep optimistic stopped notice; server may still finish in background.
            if (final?.stopped && shouldAppendAssistantMessage(final)) {
              try {
                // Belt-and-suspenders: ensure worker cancel even if stop raced.
                await appDataService.cancelTaskRun(taskId).catch(() => undefined);
                await appDataService.addMessage(taskId, {
                  role: "assistant",
                  content: final!.content,
                  images: final!.images,
                  tool_events: final!.tool_events,
                });
                await loadMessages(taskId);
              } catch (err) {
                uiError("chat:persist stop message failed", err);
              }
            } else if (!final?.stopped) {
              await loadMessages(taskId);
            }
          }
          await refreshTasks();
          if (final?.stopped) {
            const pending = pendingSteerRef.current;
            if (pending && pending.taskId === taskId) {
              pendingSteerRef.current = null;
              clearQueuePaused(taskId);
              await dispatchSend(pending.taskId, pending.text, pending.files);
              return;
            }
            if ((queuedByTaskIdRef.current[taskId] ?? []).length > 0) {
              setQueuePausedByTaskId((prev) => ({ ...prev, [taskId]: true }));
            }
            return;
          }
          clearQueuePaused(taskId);
          await drainQueue(taskId);
        },
        files,
      );
    } catch (err) {
      // Stop aborts the fetch; that path is handled inside sendMessage as stopped.
      // Do not surface a generic chat banner for abort races.
      const name = err instanceof Error ? err.name : "";
      const msg = err instanceof Error ? err.message : String(err);
      if (
        name === "AbortError" ||
        /aborted|abort/i.test(msg)
      ) {
        uiLog("chat:send aborted (outer)", { taskId });
        return;
      }
      uiError("chat:send failed", err);
      setBootError(CHAT_ERROR_MESSAGE);
    }
  }

  async function drainQueue(taskId: string) {
    const queue = queuedByTaskIdRef.current[taskId] ?? [];
    if (queue.length === 0) return;

    const [next, ...rest] = queue;
    const updated = { ...queuedByTaskIdRef.current, [taskId]: rest };
    queuedByTaskIdRef.current = updated;
    setQueuedByTaskId(updated);

    uiLog("chat:queue drain", { taskId, remaining: rest.length });
    await dispatchSend(taskId, next.text, next.files);
  }


  async function ensureTaskForSend(): Promise<string | null> {
    if (activeTaskId) return activeTaskId;
    if (!config) return null;

    try {
      if (!creatingTaskRef.current) {
        creatingTaskRef.current = appDataService
          .createTask(buildNewTaskDefaults(config))
          .finally(() => {
            creatingTaskRef.current = null;
          });
      }
      const task = await creatingTaskRef.current;
      setTasks((prev) => {
        if (prev.some((t) => t.id === task.id)) return prev;
        return sortTasks([task, ...prev]);
      });
      skipNextMessageLoadRef.current = true;
      // dispatchSend runs before React re-renders, so the effect that mirrors
      // activeTaskId into this ref has not run yet. Update it synchronously, or
      // the optimistic user bubble (and the final loadMessages) is skipped on
      // the first message of a new task.
      activeTaskIdRef.current = task.id;
      setActiveTaskId(task.id);
      setConfig((prev) =>
        prev
          ? {
              ...prev,
              default_model: task.model_name,
              default_skills: task.skills,
              default_mcp_servers: task.mcp_servers,
              default_guardrail_enabled: task.guardrail_enabled,
              default_memory_enabled: task.memory_enabled,
              default_strands_tools: task.strands_tools,
            }
          : prev,
      );
      return task.id;
    } catch (err) {
      uiError("task:create failed", err);
      setBootError(TASK_ERROR_MESSAGE);
      return null;
    }
  }

  async function handleSend(prompt: string, files: string[] = []) {
    const taskId = await ensureTaskForSend();
    if (!taskId) {
      uiError("chat:send skipped — no active task");
      return;
    }

    if (getStreamForTask(taskId).streaming) {
      const item: QueuedMessage = {
        id: crypto.randomUUID(),
        text: prompt,
        files,
      };
      uiLog("chat:queue enqueue", { taskId, queueId: item.id });
      setQueuedByTaskId((prev) => {
        const next = {
          ...prev,
          [taskId]: [...(prev[taskId] ?? []), item],
        };
        queuedByTaskIdRef.current = next;
        return next;
      });
      return;
    }

    await dispatchSend(taskId, prompt, files);
  }

  function handleNewTaskAndCloseSidebar() {
    handleNewTask();
    setSidebarOpen(false);
  }

  // Wait for session check before showing login — otherwise a saved cookie
  // briefly flashes the User ID modal, then the main app.
  if (!authReady) {
    return <div className="boot-loading">불러오는 중…</div>;
  }

  if (!userId) {
    return (
      <UserIdModal
        onSubmit={handleLogin}
        error={bootError}
        projectName={config?.projectName}
        loading={loginLoading}
      />
    );
  }

  return (
    <div
      className={`app-shell${sidebarOpen ? " sidebar-open" : ""}${sidebarCollapsed ? " sidebar-collapsed" : ""}${sidebarResizing ? " is-resizing-sidebar" : ""}`}
      style={{ ["--sidebar-width" as string]: `${sidebarWidth}px` }}
    >
      {sidebarOpen && (
        <button
          type="button"
          className="sidebar-backdrop"
          aria-label="메뉴 닫기"
          onClick={() => setSidebarOpen(false)}
        />
      )}
      <Sidebar
        userId={userId}
        tasks={tasks}
        activeTask={activeTask}
        config={config}
        drawer={drawer}
        open={sidebarOpen}
        onClose={() => setSidebarOpen(false)}
        onNewTask={handleNewTaskAndCloseSidebar}
        onSelectTask={handleSelectTask}
        onOpenDrawer={setDrawer}
        onCloseDrawer={() => setDrawer(null)}
        onPatchTask={handlePatchTask}
        onDeleteTask={handleDeleteTask}
        onLogout={handleLogout}
        onRefreshConfig={refreshConfig}
        knowledgeGraphEnabled={knowledgeGraphEnabled}
        onPatchKnowledgeGraphEnabled={async (enabled) => {
          setKnowledgeGraphEnabled(enabled);
          try {
            const session = await api.patchSessionSettings({
              knowledge_graph_enabled: enabled,
            });
            setKnowledgeGraphEnabled(session.knowledge_graph_enabled ?? enabled);
          } catch (err) {
            setKnowledgeGraphEnabled(!enabled);
            uiError("conversation map setting failed", err);
            throw err;
          }
        }}
        sidebarResizing={sidebarResizing}
        onSidebarResizeStart={onSidebarResizeStart}
        onSidebarResizeReset={onSidebarResizeReset}
        onCollapse={hideDesktopSidebar}
      />
      <div className="main-panel">
        <ChatThread
          messages={messages}
          loading={messagesLoading}
          streaming={showWaiting}
          streamText={activeStream.streamText}
          streamEvents={activeStream.streamEvents}
          taskTitle={activeTask?.title ?? "New task"}
          onMenuClick={handleMenuClick}
            sidebarHidden={!isMobileViewport && sidebarCollapsed}
          footer={
            <ChatInput
              disabled={!activeTask || messagesLoading}
              waiting={showWaiting}
              streamEvents={activeStream.streamEvents}
              streamText={activeStream.streamText}
              queuedMessages={activeQueuedMessages}
              queuePaused={activeQueuePaused}
              onRemoveQueued={handleRemoveQueued}
              onSteerQueued={handleSteerQueued}
              onResumeQueue={handleResumeQueue}
              onStop={handleStop}
              onSend={handleSend}
              onRagUploadComplete={handleRagUploadComplete}
            />
          }
        />
      </div>
    </div>
  );
}
