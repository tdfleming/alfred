import { invoke } from "@tauri-apps/api/core";
import { useCallback, useEffect, useRef, useState } from "react";
import { ChatPanel } from "../components/ChatPanel";
import { HudHeader } from "../components/HudHeader";
import { SideDrawer } from "../components/SideDrawer";
import { TelemetryRail } from "../components/TelemetryRail";
import { useAlfred } from "../hooks/useAlfred";
import { isTauriRuntime } from "../lib/client";
import type { AlfredState, TelemetrySnapshot } from "../lib/types";

const TELEMETRY_POLL_MS = 2000;

const ACTIVE_STATES: ReadonlySet<AlfredState> = new Set([
  "thinking",
  "speaking",
  "awaiting_confirmation",
]);

const SETTLED_STATES: ReadonlySet<AlfredState> = new Set([
  "idle",
  "listening",
  "stopped",
]);

/** Expanded Full Alfred HUD (~960x640) combining Header, Telemetry Rail, Chat, and Inspector Drawers. */
export function HudWindow() {
  const {
    connected,
    sidecarError,
    lastError,
    state,
    audioLevel,
    transcript,
    splash,
    permissions,
    effortMode,
    voiceEnabled,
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
  } = useAlfred({ handleCaptureVisibility: false });

  const [telemetry, setTelemetry] = useState<TelemetrySnapshot | null>(null);
  const prevConnectedRef = useRef(false);
  const prevStateRef = useRef<AlfredState>(state);
  const prevSendingRef = useRef(sending);
  const prevStreamingRef = useRef(false);
  const prevMsgCountRef = useRef(messages.length);

  const collapseToOrb = useCallback(() => {
    if (isTauriRuntime()) {
      void invoke("set_window_mode", { mode: "orb" });
    }
  }, []);

  // Poll live Mac telemetry from Rust sysinfo every 2s only while HUD is visible.
  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setInterval> | null = null;

    const poll = async () => {
      if (document.hidden) {
        return;
      }
      try {
        const snap = await invoke<TelemetrySnapshot>("get_system_telemetry");
        if (!cancelled) {
          setTelemetry(snap);
        }
      } catch {
        // Ignore transient telemetry read errors; next poll will retry.
      }
    };

    const startPolling = () => {
      if (timer !== null) {
        return;
      }
      void poll();
      timer = setInterval(() => {
        void poll();
      }, TELEMETRY_POLL_MS);
    };

    const stopPolling = () => {
      if (timer !== null) {
        clearInterval(timer);
        timer = null;
      }
    };

    const handleVisibilityChange = () => {
      if (document.hidden) {
        stopPolling();
      } else {
        startPolling();
      }
    };

    if (!document.hidden) {
      startPolling();
    }
    document.addEventListener("visibilitychange", handleVisibilityChange);

    return () => {
      cancelled = true;
      stopPolling();
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, []);

  // Populate Logs and Memory drawers on connection and when text or voice turns settle.
  useEffect(() => {
    const isStreaming = messages.some((m) => m.streaming);
    const justConnected = connected && !prevConnectedRef.current;
    const stateSettled =
      ACTIVE_STATES.has(prevStateRef.current) && SETTLED_STATES.has(state);
    const sendingFinished = prevSendingRef.current && !sending;
    const streamingFinished = prevStreamingRef.current && !isStreaming;
    const messagesAddedIdle =
      messages.length !== prevMsgCountRef.current && !sending && !isStreaming;

    prevConnectedRef.current = connected;
    prevStateRef.current = state;
    prevSendingRef.current = sending;
    prevStreamingRef.current = isStreaming;
    prevMsgCountRef.current = messages.length;

    if (!connected) {
      return;
    }

    if (
      justConnected ||
      stateSettled ||
      sendingFinished ||
      streamingFinished ||
      messagesAddedIdle
    ) {
      void refreshLogs();
      void refreshMemory();
    }
  }, [connected, state, sending, messages, refreshLogs, refreshMemory]);

  // Press Escape to collapse back to the floating Orb.
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        collapseToOrb();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [collapseToOrb]);

  // Refresh permission and server status automatically when returning from System Settings.
  useEffect(() => {
    if (!connected) {
      return;
    }
    const handleFocus = () => {
      void refreshStatus();
    };
    window.addEventListener("focus", handleFocus);
    return () => window.removeEventListener("focus", handleFocus);
  }, [connected, refreshStatus]);

  return (
    <div className="relative flex h-screen w-screen flex-col overflow-hidden bg-slate-950 text-slate-100">
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_top,_rgba(56,189,248,0.12),_transparent_55%),radial-gradient(ellipse_at_bottom_right,_rgba(99,102,241,0.10),_transparent_50%)]"
      />

      <div className="relative z-10 flex min-h-0 flex-1 flex-col">
        <HudHeader
          connected={connected}
          state={state}
          splash={splash}
          effortMode={effortMode}
          onEffortChange={setEffort}
          onCollapseToOrb={collapseToOrb}
        />

        <div className="flex min-h-0 flex-1">
          <TelemetryRail
            telemetry={telemetry}
            permissions={permissions}
            voiceEnabled={voiceEnabled}
            connected={connected}
            onToggleVoice={() => toggleVoice()}
            onTriggerListen={triggerListen}
            onEmergencyStop={emergencyStop}
            onRequestPermission={requestPermission}
          />

          <ChatPanel
            connected={connected}
            state={state}
            audioLevel={audioLevel}
            transcript={transcript}
            messages={messages}
            pendingConfirm={pendingConfirm}
            sending={sending}
            sidecarError={sidecarError}
            lastError={lastError}
            onSendMessage={sendMessage}
            onResolveConfirm={resolveConfirm}
            onClearError={clearError}
          />

          <SideDrawer
            logs={logs}
            memories={memories}
            onRefreshLogs={() => refreshLogs()}
            onRefreshMemory={refreshMemory}
            onDeleteMemory={deleteMemory}
          />
        </div>
      </div>
    </div>
  );
}
