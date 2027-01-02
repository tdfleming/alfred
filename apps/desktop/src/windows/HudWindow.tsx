import { invoke } from "@tauri-apps/api/core";
import { useCallback, useEffect, useRef, useState } from "react";
import { ChatPanel } from "../components/ChatPanel";
import { CodingJobsModal } from "../components/CodingJobsModal";
import { HudHeader } from "../components/HudHeader";
import { McpModal } from "../components/McpModal";
import { SettingsModal } from "../components/SettingsModal";
import { SideDrawer } from "../components/SideDrawer";
import { TelemetryRail } from "../components/TelemetryRail";
import { UpdateModal } from "../components/UpdateModal";
import { useAlfred } from "../hooks/useAlfred";
import { useHotkeys } from "../hooks/useHotkeys";
import { useUpdater } from "../hooks/useUpdater";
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
    status,
    llm,
    permissions,
    voiceEnabled,
    ttsEngine,
    availableVoices,
    messages,
    sessions,
    activeSessionId,
    pendingConfirm,
    memories,
    mcpServers,
    codingActions,
    codingJobs,
    activeProject,
    website,
    changeWebsite,
    logs,
    sending,
    sendMessage,
    refreshSessions,
    selectSession,
    startNewChat,
    deleteSession,
    history,
    skills,
    skillActions,
    folderActions,
    serviceActions,
    openFile,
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
  } = useAlfred({ handleCaptureVisibility: false });
  const hotkeyControls = useHotkeys();
  const { hotkeys } = hotkeyControls;
  const [dismissedProblem, setDismissedProblem] = useState<string | null>(null);
  const hotkeyProblem = hotkeys.problem === dismissedProblem ? null : hotkeys.problem;

  const [telemetry, setTelemetry] = useState<TelemetrySnapshot | null>(null);
  const [mcpOpen, setMcpOpen] = useState(false);
  const [jobsOpen, setJobsOpen] = useState(false);
  const [updatesOpen, setUpdatesOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const openUpdates = useCallback(() => setUpdatesOpen(true), []);
  const openSettings = useCallback(() => setSettingsOpen(true), []);
  const updater = useUpdater(openUpdates, openSettings);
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

  // Populate Logs, Memory, and Chats drawers on connection and when text or voice turns settle.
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

    if (justConnected) {
      void refreshLogs();
      void refreshMemory();
      void refreshSessions({ hydrateIfEmpty: true });
      void refreshMcpServers();
      void refreshCodingJobs();
      // Without the list, the "/" menu is empty until Settings is opened.
      skillActions.refresh().catch(() => {});
    } else if (
      stateSettled ||
      sendingFinished ||
      streamingFinished ||
      messagesAddedIdle
    ) {
      void refreshLogs();
      void refreshMemory();
      void refreshSessions();
    }
  }, [
    connected,
    state,
    sending,
    messages,
    refreshLogs,
    refreshMemory,
    refreshSessions,
    refreshMcpServers,
    refreshCodingJobs,
    skillActions,
  ]);

  // Press Escape to close open modals first, otherwise collapse back to the floating Orb.
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (updatesOpen) {
          setUpdatesOpen(false);
        } else if (jobsOpen) {
          setJobsOpen(false);
        } else if (mcpOpen) {
          setMcpOpen(false);
        } else if (!settingsOpen) {
          // The settings modal handles Escape itself, to protect unsaved changes.
          collapseToOrb();
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [collapseToOrb, jobsOpen, mcpOpen, settingsOpen, updatesOpen]);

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

  const isBusy = sending || messages.some((m) => m.streaming);
  const mcpConnectedCount = mcpServers.filter((s) => s.connected).length;
  const runningJobsCount = codingJobs.filter((j) => j.status === "running").length;
  const waitingJobs = codingJobs.filter((j) => j.status === "running" && j.request);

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
          llm={llm}
          onCollapseToOrb={collapseToOrb}
          onNewChat={startNewChat}
          newChatDisabled={isBusy}
          mcpConnectedCount={mcpConnectedCount}
          mcpTotalCount={mcpServers.length}
          onOpenMcp={() => {
            setMcpOpen(true);
            void refreshMcpServers();
          }}
          runningJobsCount={runningJobsCount}
          onOpenJobs={() => {
            setJobsOpen(true);
            void refreshCodingJobs();
          }}
          updateVersion={updater.status?.version}
          onOpenUpdates={openUpdates}
          onOpenSettings={openSettings}
        />

        {waitingJobs.length > 0 && !jobsOpen && (
          <div
            role="status"
            className="flex items-center justify-center gap-3 border-b border-amber-400/40 bg-amber-950/40 px-4 py-1.5 text-xs text-amber-100"
          >
            {waitingJobs.length === 1
              ? `${waitingJobs[0].agent} is waiting for your answer.`
              : `${waitingJobs.length} coding jobs are waiting for your answer.`}
            <button
              type="button"
              onClick={() => setJobsOpen(true)}
              className="rounded-md bg-amber-500/90 px-2.5 py-0.5 font-semibold text-slate-950 hover:bg-amber-400"
            >
              Answer
            </button>
          </div>
        )}

        <div className="flex min-h-0 flex-1">
          <TelemetryRail
            telemetry={telemetry}
            permissions={permissions}
            voiceEnabled={voiceEnabled}
            connected={connected}
            hotkeys={hotkeys}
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
            listenKeys={hotkeys.listen}
            messages={messages}
            pendingConfirm={pendingConfirm}
            sending={sending}
            sidecarError={sidecarError}
            sidecarPhase={sidecarPhase}
            onRestartSidecar={restartSidecar}
            lastError={lastError ?? hotkeyProblem}
            skills={skills}
            onSendMessage={sendMessage}
            onOpenFile={(path) => void openFile(path)}
            onResolveConfirm={resolveConfirm}
            onClearError={() => {
              if (!lastError) setDismissedProblem(hotkeys.problem);
              clearError();
            }}
            website={website}
            onChangeWebsite={changeWebsite}
          />

          <SideDrawer
            logs={logs}
            memories={memories}
            sessions={sessions}
            activeSessionId={activeSessionId}
            busy={isBusy}
            onRefreshLogs={() => refreshLogs()}
            onRefreshMemory={refreshMemory}
            onDeleteMemory={deleteMemory}
            onRefreshSessions={() => refreshSessions()}
            onSelectSession={selectSession}
            onDeleteSession={deleteSession}
            history={history}
          />
        </div>
      </div>

      {settingsOpen && (
        <SettingsModal
          revision={settingsRevision}
          availableVoices={availableVoices}
          ttsEngine={ttsEngine}
          speechDetectionFailed={status?.speech_detection === "failed"}
          hotkeys={hotkeyControls}
          mcpServers={mcpServers}
          updateStatus={updater.status}
          approvals={approvals}
          skills={skills}
          skillActions={skillActions}
          folderActions={folderActions}
          onLoadProjects={codingActions.projects}
          serviceActions={serviceActions}
          covered={mcpOpen || updatesOpen}
          onLoad={loadSettings}
          onSave={saveSettings}
          onTestModel={testModel}
          onPreviewVoice={previewVoice}
          onOpenMcp={() => {
            setMcpOpen(true);
            void refreshMcpServers();
          }}
          onOpenUpdates={() => {
            setUpdatesOpen(true);
            updater.check();
          }}
          onClose={() => setSettingsOpen(false)}
        />
      )}

      {updatesOpen && updater.status && (
        <UpdateModal
          status={updater.status}
          onCheck={updater.check}
          onInstall={updater.install}
          onClose={() => setUpdatesOpen(false)}
        />
      )}

      {mcpOpen && (
        <McpModal
          connected={connected}
          servers={mcpServers}
          onClose={() => setMcpOpen(false)}
          onRefresh={refreshMcpServers}
          onAdd={addMcpServers}
          onReload={reloadMcpServer}
          onUpdate={updateMcpServer}
          onDelete={deleteMcpServer}
        />
      )}

      {jobsOpen && (
        <CodingJobsModal
          connected={connected}
          jobs={codingJobs}
          actions={codingActions}
          activeProject={activeProject}
          onClose={() => setJobsOpen(false)}
          onRefresh={() => refreshCodingJobs()}
          onCancel={cancelCodingJob}
          onOpenInRex={openCodingJobInRex}
        />
      )}
    </div>
  );
}
