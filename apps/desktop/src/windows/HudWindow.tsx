import { invoke } from "@tauri-apps/api/core";
import { useCallback, useEffect, useState } from "react";
import { ChatPanel } from "../components/ChatPanel";
import { HudHeader } from "../components/HudHeader";
import { SideDrawer } from "../components/SideDrawer";
import { TelemetryRail } from "../components/TelemetryRail";
import { useAlfred } from "../hooks/useAlfred";
import { isTauriRuntime } from "../lib/client";
import type { TelemetrySnapshot } from "../lib/types";

const TELEMETRY_POLL_MS = 2000;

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
    refreshMemory,
    deleteMemory,
    refreshLogs,
    clearError,
  } = useAlfred();

  const [telemetry, setTelemetry] = useState<TelemetrySnapshot | null>(null);

  const collapseToOrb = useCallback(() => {
    if (isTauriRuntime()) {
      void invoke("set_window_mode", { mode: "orb" });
    }
  }, []);

  // Poll live Mac telemetry from Rust sysinfo every 2s while HUD is mounted.
  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }

    let cancelled = false;
    const poll = async () => {
      try {
        const snap = await invoke<TelemetrySnapshot>("get_system_telemetry");
        if (!cancelled) {
          setTelemetry(snap);
        }
      } catch {
        // Ignore transient telemetry read errors; next poll will retry.
      }
    };

    void poll();
    const timer = setInterval(() => {
      void poll();
    }, TELEMETRY_POLL_MS);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

  // Populate Logs and Memory drawers on connection and after completed turns.
  useEffect(() => {
    if (!connected || sending) {
      return;
    }
    void refreshLogs();
    void refreshMemory();
  }, [connected, messages.length, sending, refreshLogs, refreshMemory]);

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
