import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { useCallback, useEffect, useRef, useState } from "react";
import { AlfredClient, isTauriRuntime } from "../lib/client";
import type {
  ActionLogEntry,
  AlfredState,
  ChatMessage,
  ConfirmRequest,
  EffortMode,
  MemoryFact,
  PermissionKind,
  PermissionsStatus,
  SidecarConnection,
  SplashStatus,
  StatusResponse,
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
  messages: ChatMessage[];
  pendingConfirm: ConfirmRequest | null;
  memories: MemoryFact[];
  logs: ActionLogEntry[];
  sending: boolean;
  sendMessage: (text: string) => Promise<void>;
  resolveConfirm: (requestId: string, approved: boolean) => Promise<void>;
  setEffort: (mode: EffortMode) => Promise<void>;
  toggleVoice: (enabled?: boolean) => Promise<void>;
  triggerListen: () => Promise<void>;
  emergencyStop: () => Promise<void>;
  refreshStatus: () => Promise<void>;
  requestPermission: (permission: PermissionKind) => Promise<void>;
  refreshMemory: () => Promise<void>;
  deleteMemory: (factId: number) => Promise<void>;
  refreshLogs: (limit?: number) => Promise<void>;
  clearError: () => void;
}

function makeMessageId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `msg-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

/**
 * Connects a Tauri webview to the Alfred sidecar over REST + WebSocket and
 * bridges Tauri lifecycle, visibility, and hotkey events.
 */
export function useAlfred(options: UseAlfredOptions = {}): UseAlfredResult {
  const handleCaptureVisibility =
    options.handleCaptureVisibility ?? shouldHandleCaptureVisibility();
  const clientRef = useRef<AlfredClient | null>(null);
  const connectedRef = useRef(false);
  const sessionIdRef = useRef<string | null>(null);
  const streamingMsgIdRef = useRef<string | null>(null);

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
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [pendingConfirm, setPendingConfirm] = useState<ConfirmRequest | null>(null);
  const [memories, setMemories] = useState<MemoryFact[]>([]);
  const [logs, setLogs] = useState<ActionLogEntry[]>([]);
  const [sending, setSending] = useState(false);

  const applyStatus = useCallback((next: StatusResponse) => {
    setStatus(next);
    setSplash(next.splash);
    setPermissions(next.permissions);
    setEffortMode(next.effort_mode);
    setVoiceEnabled(next.voice_enabled);
    setAecActive(next.aec_active);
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
          sessionIdRef.current = event.payload.session_id;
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
          sessionIdRef.current = event.payload.session_id;
        }
        const activeId = streamingMsgIdRef.current;
        streamingMsgIdRef.current = null;
        setSending(false);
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
      case "error":
        setLastError(`${event.payload.source}: ${event.payload.message}`);
        setSending(false);
        break;
      case "hide_for_capture":
      case "restore_after_capture":
        break;
    }
  }, []);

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
            setSending(false);
            setState("stopped");
          }),
        );
        unlisteners.push(
          await listen<string>("hotkey_error", (ev) => {
            if (!active) return;
            setLastError(ev.payload);
          }),
        );

        const conn = await invoke<SidecarConnection>("get_sidecar_connection");
        if (!active) return;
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
  }, [connectWith]);

  const sendMessage = useCallback(async (text: string) => {
    const trimmed = text.trim();
    const client = clientRef.current;
    if (!trimmed || !client || !client.hasValidToken) {
      return;
    }

    setSending(true);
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
      sessionIdRef.current = res.session_id;
    } catch (err) {
      setSending(false);
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const resolveConfirm = useCallback(async (requestId: string, approved: boolean) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      await client.resolveConfirm(requestId, approved);
      setPendingConfirm((prev) => (prev && prev.request_id === requestId ? null : prev));
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const setEffort = useCallback(async (mode: EffortMode) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.setEffort(mode);
      setEffortMode(res.effort_mode);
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
    setSending(false);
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
    messages,
    pendingConfirm,
    memories,
    logs,
    sending,
    sendMessage,
    resolveConfirm,
    setEffort,
    toggleVoice,
    triggerListen,
    emergencyStop,
    refreshStatus,
    requestPermission,
    refreshMemory,
    deleteMemory,
    refreshLogs,
    clearError,
  };
}
