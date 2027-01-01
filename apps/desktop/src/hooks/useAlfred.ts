import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ApprovalActions } from "../components/ApprovalsSection";
import { AlfredClient, SidecarRequestError, isTauriRuntime } from "../lib/client";
import type { ResolveConfirm } from "../lib/confirm";
import type {
  ActionLogEntry,
  AlfredState,
  ChatMessage,
  CodingJobRecord,
  ConfirmRequest,
  EffortMode,
  MCPServerPatch,
  MCPServerStatus,
  MCPServerUpsertPayload,
  MemoryFact,
  ModelTestResult,
  PermissionKind,
  PermissionsStatus,
  SessionSummary,
  SidecarConnection,
  SidecarStatus,
  SettingsSnapshot,
  SplashStatus,
  StatusResponse,
  StoredMessage,
  VoiceOption,
  WsEvent,
} from "../lib/types";

export interface UseAlfredOptions {
  handleCaptureVisibility?: boolean;
}

export function shouldHandleCaptureVisibility(search?: string): boolean {
  const query =
    search !== undefined
      ? search
      : typeof window !== "undefined"
        ? window.location.search
        : "";
  const view = new URLSearchParams(query).get("view");
  return view === null || view === "orb";
}

export function nextStateFromAudioLevel(
  current: AlfredState,
  incoming?: AlfredState,
): AlfredState {
  if (!incoming || current === "stopped") {
    return current;
  }
  return incoming;
}

export interface UseAlfredResult {
  connected: boolean;
  sidecarError: string | null;
  lastError: string | null;
  state: AlfredState;
  audioLevel: number;
  transcript: string;
  status: StatusResponse | null;
  splash: SplashStatus | null;
  permissions: PermissionsStatus | null;
  effortMode: EffortMode;
  voiceEnabled: boolean;
  aecActive: boolean;
  ttsVoice: string;
  ttsSpeed: number;
  ttsEngine: string;
  availableVoices: VoiceOption[];
  messages: ChatMessage[];
  sessions: SessionSummary[];
  activeSessionId: string | null;
  pendingConfirm: ConfirmRequest | null;
  memories: MemoryFact[];
  mcpServers: MCPServerStatus[];
  codingJobs: CodingJobRecord[];
  activeProject: string | null;
  logs: ActionLogEntry[];
  sending: boolean;
  sendMessage: (text: string) => Promise<void>;
  refreshSessions: (options?: {
    limit?: number;
    hydrateIfEmpty?: boolean;
  }) => Promise<void>;
  selectSession: (sessionId: string) => Promise<void>;
  startNewChat: () => Promise<void>;
  deleteSession: (sessionId: string) => Promise<void>;
  refreshMcpServers: () => Promise<void>;
  addMcpServers: (payload: MCPServerUpsertPayload) => Promise<void>;
  reloadMcpServer: (name: string) => Promise<void>;
  updateMcpServer: (
    name: string,
    patch: MCPServerPatch,
  ) => Promise<void>;
  deleteMcpServer: (name: string) => Promise<void>;
  refreshCodingJobs: (limit?: number) => Promise<void>;
  cancelCodingJob: (jobId: string) => Promise<void>;
  openCodingJobInRex: (jobId: string) => Promise<void>;
  /** Whether the sidecar process is running, starting again, or needs a manual restart. */
  sidecarPhase: SidecarStatus["phase"];
  restartSidecar: () => Promise<void>;
  resolveConfirm: ResolveConfirm;
  approvals: ApprovalActions;
  toggleVoice: (enabled?: boolean) => Promise<void>;
  triggerListen: () => Promise<void>;
  /** Speak a sample, optionally with a voice and speed that are not saved yet. */
  previewVoice: (sample: { voice?: string; speed?: number }) => Promise<void>;
  emergencyStop: () => Promise<void>;
  refreshStatus: () => Promise<void>;
  requestPermission: (permission: PermissionKind) => Promise<void>;
  refreshMemory: () => Promise<void>;
  deleteMemory: (factId: number) => Promise<void>;
  refreshLogs: (limit?: number) => Promise<void>;
  clearError: () => void;
  /** Increases whenever any window or tool saves settings. */
  settingsRevision: number;
  loadSettings: () => Promise<SettingsSnapshot>;
  saveSettings: (changes: Record<string, unknown>) => Promise<SettingsSnapshot>;
  testModel: (baseUrl: string, model: string) => Promise<ModelTestResult>;
}

function makeMessageId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `msg-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function toChatMessages(stored: StoredMessage[]): ChatMessage[] {
  return stored.map((msg) => ({
    id: `db-${msg.id}`,
    role: msg.role,
    content: msg.content,
    streaming: false,
    createdAt: msg.created_at,
  }));
}

/**
 * Connects a Tauri webview to the Alfred sidecar over REST + WebSocket and
 * bridges Tauri lifecycle, visibility, and hotkey events.
 */
export function useAlfred(options: UseAlfredOptions = {}): UseAlfredResult {
  const handleCaptureVisibility =
    options.handleCaptureVisibility ?? shouldHandleCaptureVisibility();
  const [settingsRevision, setSettingsRevision] = useState(0);
  const clientRef = useRef<AlfredClient | null>(null);
  const connectedRef = useRef(false);
  const sessionIdRef = useRef<string | null>(null);
  const streamingMsgIdRef = useRef<string | null>(null);
  const sendingRef = useRef(false);
  const hasHydratedSessionRef = useRef(false);

  const [connected, setConnected] = useState(false);
  const [sidecarError, setSidecarError] = useState<string | null>(null);
  const [lastError, setLastError] = useState<string | null>(null);
  const [state, setState] = useState<AlfredState>("offline");
  const [audioLevel, setAudioLevel] = useState(0);
  const [transcript, setTranscript] = useState("");
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [splash, setSplash] = useState<SplashStatus | null>(null);
  const [permissions, setPermissions] = useState<PermissionsStatus | null>(null);
  const [effortMode, setEffortMode] = useState<EffortMode>("auto");
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const [aecActive, setAecActive] = useState(false);
  const [ttsVoice, setTtsVoice] = useState("bm_george");
  const [ttsSpeed, setTtsSpeed] = useState(1.0);
  const [ttsEngine, setTtsEngine] = useState("say");
  const [availableVoices, setAvailableVoices] = useState<VoiceOption[]>([]);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [sidecarPhase, setSidecarPhase] = useState<SidecarStatus["phase"]>("starting");
  const restartedRef = useRef(false);
  /** A request that got no response, which may mean the sidecar just stopped. */
  const unansweredRef = useRef(false);
  const [pendingConfirm, setPendingConfirm] = useState<ConfirmRequest | null>(null);
  const [memories, setMemories] = useState<MemoryFact[]>([]);
  const [mcpServers, setMcpServers] = useState<MCPServerStatus[]>([]);
  const [codingJobs, setCodingJobs] = useState<CodingJobRecord[]>([]);
  const [activeProject, setActiveProject] = useState<string | null>(null);
  const [logs, setLogs] = useState<ActionLogEntry[]>([]);
  const [sending, setSending] = useState(false);

  const setActiveSession = useCallback((nextId: string | null) => {
    sessionIdRef.current = nextId;
    setActiveSessionId(nextId);
  }, []);

  const setSendingState = useCallback((next: boolean) => {
    sendingRef.current = next;
    setSending(next);
  }, []);

  const applyStatus = useCallback((next: StatusResponse) => {
    setStatus(next);
    setSplash(next.splash);
    setPermissions(next.permissions);
    setEffortMode(next.effort_mode);
    setVoiceEnabled(next.voice_enabled);
    setAecActive(next.aec_active);
    if (next.tts_voice) setTtsVoice(next.tts_voice);
    if (typeof next.tts_speed === "number") setTtsSpeed(next.tts_speed);
    if (next.tts_engine) setTtsEngine(next.tts_engine);
    if (Array.isArray(next.available_voices)) setAvailableVoices(next.available_voices);
    setState(next.voice_state);
  }, []);

  const refreshStatus = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const next = await client.getStatus();
      applyStatus(next);
      setSidecarError(null);
      setLastError(null);
    } catch (err) {
      if (connectedRef.current) {
        const msg = err instanceof Error ? err.message : String(err);
        setLastError(msg);
      }
    }
  }, [applyStatus]);

  const handleWsEvent = useCallback((event: WsEvent) => {
    switch (event.type) {
      case "state_changed":
        setState(event.payload.state);
        if (event.payload.state !== "listening" && event.payload.state !== "speaking") {
          setAudioLevel(0);
        }
        break;
      case "audio_level":
        setAudioLevel(Math.max(0, Math.min(1, event.payload.level)));
        if (event.payload.state) {
          const incoming = event.payload.state;
          setState((prev) => nextStateFromAudioLevel(prev, incoming));
        }
        break;
      case "transcript":
        setTranscript(event.payload.text);
        if (event.payload.source !== "confirmation" && event.payload.command_text) {
          const text = event.payload.command_text.trim();
          if (text) {
            setMessages((prev) => [
              ...prev,
              {
                id: makeMessageId(),
                role: "user",
                content: text,
                createdAt: new Date().toISOString(),
              },
            ]);
          }
        }
        break;
      case "token_delta": {
        if (event.payload.session_id) {
          setActiveSession(event.payload.session_id);
        }
        const delta = event.payload.delta;
        setMessages((prev) => {
          const activeId = streamingMsgIdRef.current;
          if (activeId) {
            const idx = prev.findIndex((m) => m.id === activeId);
            if (idx !== -1) {
              const updated = [...prev];
              updated[idx] = {
                ...updated[idx],
                content: updated[idx].content + delta,
                streaming: true,
              };
              return updated;
            }
          }
          const newId = makeMessageId();
          streamingMsgIdRef.current = newId;
          return [
            ...prev,
            {
              id: newId,
              role: "assistant",
              content: delta,
              streaming: true,
              createdAt: new Date().toISOString(),
            },
          ];
        });
        break;
      }
      case "draft_discarded":
        // Text streamed before a tool call is not an answer; the tool result may contradict it.
        setMessages((prev) =>
          prev.map((m) => (m.id === streamingMsgIdRef.current ? { ...m, content: "" } : m)),
        );
        break;
      case "tool_call":
        setMessages((prev) => {
          const activeId = streamingMsgIdRef.current;
          if (activeId) {
            const idx = prev.findIndex((m) => m.id === activeId);
            if (idx !== -1) {
              const updated = [...prev];
              const existing = updated[idx].toolCalls ?? [];
              updated[idx] = {
                ...updated[idx],
                toolCalls: [...existing, event.payload],
              };
              return updated;
            }
          }
          const newId = makeMessageId();
          streamingMsgIdRef.current = newId;
          return [
            ...prev,
            {
              id: newId,
              role: "assistant",
              content: "",
              streaming: true,
              toolCalls: [event.payload],
              createdAt: new Date().toISOString(),
            },
          ];
        });
        break;
      case "turn_complete": {
        if (event.payload.session_id) {
          setActiveSession(event.payload.session_id);
        }
        const activeId = streamingMsgIdRef.current;
        streamingMsgIdRef.current = null;
        setSendingState(false);
        setMessages((prev) => {
          if (activeId) {
            const idx = prev.findIndex((m) => m.id === activeId);
            if (idx !== -1) {
              const updated = [...prev];
              updated[idx] = {
                ...updated[idx],
                content: event.payload.reply || updated[idx].content,
                streaming: false,
                cancelled: event.payload.cancelled,
              };
              return updated;
            }
          }
          if (!event.payload.reply && !event.payload.cancelled) {
            return prev;
          }
          return [
            ...prev,
            {
              id: makeMessageId(),
              role: "assistant",
              content: event.payload.reply,
              streaming: false,
              cancelled: event.payload.cancelled,
              createdAt: new Date().toISOString(),
            },
          ];
        });
        break;
      }
      case "confirm_request":
        setPendingConfirm(event.payload);
        setState("awaiting_confirmation");
        break;
      case "confirm_resolved":
        setPendingConfirm((prev) =>
          prev && prev.request_id === event.payload.request_id ? null : prev,
        );
        setState((prev) => (prev === "awaiting_confirmation" ? "thinking" : prev));
        break;
      case "splash_status":
        setSplash(event.payload);
        break;
      case "session_changed": {
        const nextId = event.payload.session_id;
        if (nextId === null) {
          if (!sendingRef.current && streamingMsgIdRef.current === null) {
            setActiveSession(null);
            streamingMsgIdRef.current = null;
            setMessages([]);
          }
          break;
        }
        if (
          nextId !== sessionIdRef.current &&
          !sendingRef.current &&
          streamingMsgIdRef.current === null
        ) {
          setActiveSession(nextId);
          const client = clientRef.current;
          if (client?.hasValidToken) {
            void client
              .getSessionMessages(nextId)
              .then((msgRes) => {
                if (
                  sessionIdRef.current === nextId &&
                  !sendingRef.current &&
                  streamingMsgIdRef.current === null
                ) {
                  setMessages(toChatMessages(msgRes.messages));
                }
              })
              .catch(() => {
                // Non-fatal; user can switch/refresh manually.
              });
          }
        }
        break;
      }
      case "coding_job_updated": {
        const incoming = event.payload.job;
        setActiveProject(event.payload.active_project);
        setCodingJobs((prev) => {
          const idx = prev.findIndex((item) => item.id === incoming.id);
          if (idx === -1) {
            return [incoming, ...prev];
          }
          const next = [...prev];
          next[idx] = incoming;
          return next;
        });
        break;
      }
      case "settings_updated":
        setSettingsRevision((prev) => prev + 1);
        void refreshStatus();
        break;
      case "error":
        setLastError(`${event.payload.source}: ${event.payload.message}`);
        setSendingState(false);
        break;
      case "set_window_mode": {
        const mode = event.payload.mode;
        const requestId = event.payload.request_id;
        if (isTauriRuntime() && (mode === "orb" || mode === "hud")) {
          const invokeArgs = requestId ? { mode, requestId } : { mode };
          void invoke("set_window_mode", invokeArgs)
            .then(() => {
              if (requestId && clientRef.current?.hasValidToken) {
                void clientRef.current.ackWindowMode(requestId).catch(() => {
                  // Best-effort ack if sidecar disconnected mid-switch.
                });
              }
            })
            .catch(() => {
              // Ignore transient window mode IPC errors.
            });
        }
        break;
      }
      case "hide_for_capture":
      case "restore_after_capture":
        break;
    }
  }, [refreshStatus, setActiveSession, setSendingState]);

  const connectWith = useCallback(
    (conn: SidecarConnection) => {
      // SidecarState::unavailable returns an empty token; refuse to connect until ready.
      if (!conn.token || conn.token.trim() === "") {
        clientRef.current?.disconnect();
        clientRef.current = null;
        connectedRef.current = false;
        setConnected(false);
        setState("offline");
        return;
      }

      clientRef.current?.disconnect();
      const client = new AlfredClient(conn, {
        handleCaptureVisibility,
        onHideForCapture: handleCaptureVisibility
          ? async () => {
              if (isTauriRuntime()) {
                await invoke("hide_for_capture");
              }
            }
          : undefined,
        onRestoreAfterCapture: handleCaptureVisibility
          ? async () => {
              if (isTauriRuntime()) {
                await invoke("restore_after_capture");
              }
            }
          : undefined,
        onConnectionChange: (isConn) => {
          connectedRef.current = isConn;
          setConnected(isConn);
          if (isConn) {
            setSidecarError(null);
            setLastError(null);
            void refreshStatus();
          } else {
            setState((prev) => (prev === "stopped" ? prev : "offline"));
          }
        },
      });

      clientRef.current = client;
      client.connect(handleWsEvent);
    },
    [handleCaptureVisibility, handleWsEvent, refreshStatus],
  );

  const applySidecarStatus = useCallback(
    (next: SidecarStatus) => {
      setSidecarPhase(next.phase);
      setSidecarError(next.phase === "failed" ? (next.message ?? "Alfred's backend stopped.") : null);
      if (next.phase !== "restarting") {
        return;
      }
      restartedRef.current = true;
      clientRef.current?.disconnect();
      clientRef.current = null;
      connectedRef.current = false;
      setConnected(false);
      setState("offline");
      setPendingConfirm(null);

      const interrupted =
        unansweredRef.current || sendingRef.current || streamingMsgIdRef.current !== null;
      unansweredRef.current = false;
      streamingMsgIdRef.current = null;
      setSendingState(false);
      if (interrupted) {
        setMessages((prev) => [
          ...prev
            .filter((m) => !m.streaming || m.content || m.toolCalls?.length)
            .map((m) => (m.streaming ? { ...m, streaming: false, cancelled: true } : m)),
          {
            id: makeMessageId(),
            role: "assistant",
            content:
              "My backend stopped, so I lost that reply. Anything I had already started may have partly finished, so please check before asking again.",
            createdAt: new Date().toISOString(),
          },
        ]);
      }
    },
    [setSendingState],
  );

  /** Keep a replaced sidecar on the chat this window shows, rather than the latest one. */
  const restoreChat = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !restartedRef.current || !hasHydratedSessionRef.current) {
      return;
    }
    try {
      if (sessionIdRef.current) {
        await client.selectSession(sessionIdRef.current);
      } else {
        await client.newSession();
      }
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const restartSidecar = useCallback(async () => {
    try {
      await invoke("restart_sidecar");
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    let active = true;
    const unlisteners: UnlistenFn[] = [];

    const bootstrap = async () => {
      if (!isTauriRuntime()) {
        return;
      }

      try {
        unlisteners.push(
          await listen<SidecarConnection>("sidecar_ready", (ev) => {
            if (!active) return;
            setSidecarError(null);
            connectWith(ev.payload);
            void restoreChat();
          }),
        );
        unlisteners.push(
          await listen<SidecarStatus>("sidecar_status", (ev) => {
            if (active) applySidecarStatus(ev.payload);
          }),
        );
        unlisteners.push(
          await listen<string>("sidecar_error", (ev) => {
            if (!active) return;
            setSidecarError(ev.payload);
            setState("offline");
          }),
        );
        unlisteners.push(
          await listen<boolean>("voice_toggled", (ev) => {
            if (!active) return;
            setVoiceEnabled(ev.payload);
          }),
        );
        unlisteners.push(
          await listen("emergency_stop", () => {
            if (!active) return;
            setPendingConfirm(null);
            setSendingState(false);
            setState("stopped");
          }),
        );
        unlisteners.push(
          await listen<string>("hotkey_error", (ev) => {
            if (!active) return;
            setLastError(ev.payload);
          }),
        );

        // It may have failed before this window was listening.
        const status = await invoke<SidecarStatus | undefined>("get_sidecar_status");
        const conn = await invoke<SidecarConnection>("get_sidecar_connection");
        if (!active) return;
        if (status) applySidecarStatus(status);
        if (conn.token && conn.token.trim() !== "") {
          connectWith(conn);
        } else {
          setState("offline");
        }
      } catch (err) {
        if (!active) return;
        setSidecarError(err instanceof Error ? err.message : String(err));
        setState("offline");
      }
    };

    void bootstrap();

    return () => {
      active = false;
      for (const unlisten of unlisteners) {
        unlisten();
      }
      clientRef.current?.disconnect();
      clientRef.current = null;
    };
  }, [applySidecarStatus, connectWith, restoreChat]);

  const sendMessage = useCallback(async (text: string) => {
    const trimmed = text.trim();
    const client = clientRef.current;
    if (!trimmed || !client || !client.hasValidToken) {
      return;
    }

    unansweredRef.current = false;
    setSendingState(true);
    setLastError(null);
    setMessages((prev) => [
      ...prev,
      {
        id: makeMessageId(),
        role: "user",
        content: trimmed,
        createdAt: new Date().toISOString(),
      },
    ]);

    try {
      const res = await client.sendChat(trimmed, sessionIdRef.current, "text");
      setActiveSession(res.session_id);
    } catch (err) {
      // Once a replacement is running, this failure has already been explained in the chat.
      if (clientRef.current !== client) {
        return;
      }
      unansweredRef.current = !(err instanceof SidecarRequestError);
      setSendingState(false);
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [setActiveSession, setSendingState]);

  const refreshSessions = useCallback(
    async (options: { limit?: number; hydrateIfEmpty?: boolean } = {}) => {
      const client = clientRef.current;
      if (!client || !client.hasValidToken) {
        return;
      }
      const { limit = 50, hydrateIfEmpty = false } = options;
      try {
        const res = await client.getSessions(limit);
        setSessions(res.sessions);

        if (hydrateIfEmpty && !hasHydratedSessionRef.current) {
          hasHydratedSessionRef.current = true;
          const targetId = res.active_session_id ?? res.sessions[0]?.id ?? null;
          if (
            targetId &&
            sessionIdRef.current === null &&
            !sendingRef.current &&
            streamingMsgIdRef.current === null
          ) {
            const msgRes = await client.getSessionMessages(targetId);
            if (
              !sendingRef.current &&
              streamingMsgIdRef.current === null &&
              sessionIdRef.current === null
            ) {
              setActiveSession(targetId);
              setMessages(toChatMessages(msgRes.messages));
            }
          }
        }
      } catch (err) {
        setLastError(err instanceof Error ? err.message : String(err));
      }
    },
    [setActiveSession],
  );

  const selectSession = useCallback(
    async (sessionId: string) => {
      const client = clientRef.current;
      if (
        !client ||
        !client.hasValidToken ||
        sendingRef.current ||
        streamingMsgIdRef.current !== null
      ) {
        return;
      }
      try {
        const res = await client.selectSession(sessionId);
        hasHydratedSessionRef.current = true;
        setActiveSession(res.session_id);
        streamingMsgIdRef.current = null;
        setMessages(toChatMessages(res.messages));
        setLastError(null);
      } catch (err) {
        setLastError(err instanceof Error ? err.message : String(err));
      }
    },
    [setActiveSession],
  );

  const startNewChat = useCallback(async () => {
    const client = clientRef.current;
    if (
      !client ||
      !client.hasValidToken ||
      sendingRef.current ||
      streamingMsgIdRef.current !== null
    ) {
      return;
    }
    try {
      await client.newSession();
      hasHydratedSessionRef.current = true;
      setActiveSession(null);
      streamingMsgIdRef.current = null;
      setMessages([]);
      setLastError(null);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [setActiveSession]);

  const deleteSession = useCallback(
    async (sessionId: string) => {
      const client = clientRef.current;
      if (
        !client ||
        !client.hasValidToken ||
        (sessionId === sessionIdRef.current &&
          (sendingRef.current || streamingMsgIdRef.current !== null))
      ) {
        return;
      }
      try {
        const res = await client.deleteSession(sessionId);
        setSessions((prev) => prev.filter((item) => item.id !== sessionId));
        if (sessionId === sessionIdRef.current) {
          setActiveSession(res.active_session_id);
          streamingMsgIdRef.current = null;
          setMessages([]);
        }
      } catch (err) {
        setLastError(err instanceof Error ? err.message : String(err));
      }
    },
    [setActiveSession],
  );

  const resolveConfirm = useCallback<ResolveConfirm>(async (requestId, approved, optionId) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      await client.resolveConfirm(requestId, approved, optionId);
      setPendingConfirm((prev) => (prev && prev.request_id === requestId ? null : prev));
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const toggleVoice = useCallback(
    async (enabled?: boolean) => {
      const client = clientRef.current;
      if (!client || !client.hasValidToken) {
        return;
      }
      const next = enabled ?? !voiceEnabled;
      try {
        const res = await client.toggleVoice(next);
        setVoiceEnabled(res.enabled);
        setState(res.voice_state);
      } catch (err) {
        setLastError(err instanceof Error ? err.message : String(err));
      }
    },
    [voiceEnabled],
  );

  const triggerListen = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.triggerListen();
      setState(res.state);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const emergencyStop = useCallback(async () => {
    setPendingConfirm(null);
    setSendingState(false);
    setState("stopped");
    try {
      if (isTauriRuntime()) {
        await invoke("trigger_emergency_stop");
      } else if (clientRef.current?.hasValidToken) {
        await clientRef.current.emergencyStop();
      }
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const requestPermission = useCallback(async (permission: PermissionKind) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.requestPermission(permission);
      setPermissions(res.permissions);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const refreshMemory = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getMemory();
      setMemories(res.memories);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const deleteMemory = useCallback(async (factId: number) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      await client.deleteMemory(factId);
      setMemories((prev) => prev.filter((item) => item.id !== factId));
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const refreshMcpServers = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getMcpServers();
      setMcpServers(res.servers);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const addMcpServers = useCallback(async (payload: MCPServerUpsertPayload) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.addMcpServers(payload);
    setMcpServers(res.servers);
  }, []);

  const reloadMcpServer = useCallback(async (name: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.reloadMcpServer(name);
    setMcpServers((prev) =>
      prev.map((item) => (item.name === name ? res.server : item)),
    );
  }, []);

  const updateMcpServer = useCallback(
    async (
      name: string,
      patch: MCPServerPatch,
    ) => {
      const client = clientRef.current;
      if (!client || !client.hasValidToken) {
        throw new Error("Sidecar is offline.");
      }
      const res = await client.updateMcpServer(name, patch);
      setMcpServers((prev) =>
        prev.map((item) => (item.name === name ? res.server : item)),
      );
    },
    [],
  );

  const deleteMcpServer = useCallback(async (name: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    await client.deleteMcpServer(name);
    setMcpServers((prev) => prev.filter((item) => item.name !== name));
  }, []);

  const refreshCodingJobs = useCallback(async (limit = 30) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getCodingJobs(limit);
      setCodingJobs(res.jobs);
      setActiveProject(res.active_project);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const cancelCodingJob = useCallback(async (jobId: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.cancelCodingJob(jobId);
    setCodingJobs((prev) => {
      const idx = prev.findIndex((item) => item.id === res.job.id);
      if (idx === -1) return [res.job, ...prev];
      const next = [...prev];
      next[idx] = res.job;
      return next;
    });
  }, []);

  const openCodingJobInRex = useCallback(async (jobId: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.openCodingJobInRex(jobId);
    if (res.job) {
      const updatedJob = res.job;
      setCodingJobs((prev) => {
        const idx = prev.findIndex((item) => item.id === updatedJob.id);
        if (idx === -1) return [updatedJob, ...prev];
        const next = [...prev];
        next[idx] = updatedJob;
        return next;
      });
    }
  }, []);

  const refreshLogs = useCallback(async (limit = 100) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getLogs(limit);
      setLogs(res.logs);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const clearError = useCallback(() => {
    setLastError(null);
  }, []);

  const requireClient = useCallback((): AlfredClient => {
    const client = clientRef.current;
    if (!client?.hasValidToken) {
      throw new Error("Alfred is not connected yet.");
    }
    return client;
  }, []);
  const approvals = useMemo<ApprovalActions>(
    () => ({
      load: async () => requireClient().getApprovals(),
      add: async (toolName, effect) => {
        await requireClient().addApprovalRule(toolName, effect);
      },
      remove: async (ruleId) => {
        await requireClient().deleteApprovalRule(ruleId);
      },
    }),
    [requireClient],
  );
  const loadSettings = useCallback(async () => requireClient().getSettings(), [requireClient]);
  const saveSettings = useCallback(
    async (changes: Record<string, unknown>) => requireClient().updateSettings(changes),
    [requireClient],
  );
  const previewVoice = useCallback(
    async (sample: { voice?: string; speed?: number }) => {
      await requireClient().previewVoice(sample);
    },
    [requireClient],
  );
  const testModel = useCallback(
    async (baseUrl: string, model: string) => requireClient().testModel(baseUrl, model),
    [requireClient],
  );

  return {
    connected,
    sidecarError,
    lastError,
    state,
    audioLevel,
    transcript,
    status,
    splash,
    permissions,
    effortMode,
    voiceEnabled,
    aecActive,
    ttsVoice,
    ttsSpeed,
    ttsEngine,
    availableVoices,
    messages,
    sessions,
    activeSessionId,
    pendingConfirm,
    memories,
    mcpServers,
    codingJobs,
    activeProject,
    logs,
    sending,
    sendMessage,
    refreshSessions,
    selectSession,
    startNewChat,
    deleteSession,
    refreshMcpServers,
    addMcpServers,
    reloadMcpServer,
    updateMcpServer,
    deleteMcpServer,
    refreshCodingJobs,
    cancelCodingJob,
    openCodingJobInRex,
    sidecarPhase,
    restartSidecar,
    resolveConfirm,
    approvals,
    toggleVoice,
    triggerListen,
    previewVoice,
    emergencyStop,
    refreshStatus,
    requestPermission,
    refreshMemory,
    deleteMemory,
    refreshLogs,
    clearError,
    settingsRevision,
    loadSettings,
    saveSettings,
    testModel,
  };
}
