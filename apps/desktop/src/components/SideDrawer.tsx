import { useState } from "react";
import type { ActionLogEntry, MemoryFact, SessionSummary } from "../lib/types";

export interface SideDrawerProps {
  logs: ActionLogEntry[];
  memories: MemoryFact[];
  sessions: SessionSummary[];
  activeSessionId: string | null;
  busy?: boolean;
  onRefreshLogs: () => void | Promise<void>;
  onRefreshMemory: () => void | Promise<void>;
  onDeleteMemory: (factId: number) => void | Promise<void>;
  onRefreshSessions: () => void | Promise<void>;
  onSelectSession: (sessionId: string) => void | Promise<void>;
  onDeleteSession: (sessionId: string) => void | Promise<void>;
}

type DrawerTab = "logs" | "memory" | "chats";

function formatSessionTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso.slice(11, 16) || "--:--";
  }
  const now = new Date();
  const isToday =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (isToday) {
    const hh = String(date.getHours()).padStart(2, "0");
    const mm = String(date.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }
  const months = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
  ];
  return `${months[date.getMonth()]} ${date.getDate()}`;
}

function formatLogTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso.slice(11, 16) || "--:--";
  }
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function statusBadge(entry: ActionLogEntry): { label: string; colorClass: string } {
  const sec = (entry.duration_ms / 1000).toFixed(2);
  if (entry.status === "ok" || entry.status === "success") {
    return {
      label: `✓ ${entry.safety_tier} (${sec}s)`,
      colorClass: "text-emerald-300",
    };
  }
  return {
    label: `✕ ${entry.status} (${sec}s)`,
    colorClass: "text-rose-300",
  };
}

/** Right HUD drawer switching between live actions.log entries, persistent Memory facts, and Chats. */
export function SideDrawer({
  logs,
  memories,
  sessions,
  activeSessionId,
  busy = false,
  onRefreshLogs,
  onRefreshMemory,
  onDeleteMemory,
  onRefreshSessions,
  onSelectSession,
  onDeleteSession,
}: SideDrawerProps) {
  const [activeTab, setActiveTab] = useState<DrawerTab>("logs");

  const handleSelectTab = (tab: DrawerTab) => {
    setActiveTab(tab);
    if (tab === "logs") {
      void onRefreshLogs();
    } else if (tab === "memory") {
      void onRefreshMemory();
    } else {
      void onRefreshSessions();
    }
  };

  return (
    <aside className="flex w-64 shrink-0 flex-col border-l border-slate-800/80 bg-slate-950/60 backdrop-blur-xl">
      <div
        role="tablist"
        aria-label="HUD Inspector"
        className="flex shrink-0 items-center gap-1 border-b border-slate-800/80 p-2"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "logs"}
          onClick={() => handleSelectTab("logs")}
          className={`flex-1 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
            activeTab === "logs"
              ? "bg-slate-800 text-white shadow-sm"
              : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
          }`}
        >
          Logs
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "memory"}
          onClick={() => handleSelectTab("memory")}
          className={`flex-1 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
            activeTab === "memory"
              ? "bg-slate-800 text-white shadow-sm"
              : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
          }`}
        >
          Memory
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "chats"}
          onClick={() => handleSelectTab("chats")}
          className={`flex-1 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
            activeTab === "chats"
              ? "bg-slate-800 text-white shadow-sm"
              : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
          }`}
        >
          Chats
        </button>
      </div>

      {activeTab === "logs" ? (
        <div
          role="tabpanel"
          aria-label="Logs"
          className="min-h-0 flex-1 overflow-y-auto p-3"
        >
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
              actions.log
            </span>
            <button
              type="button"
              onClick={() => void onRefreshLogs()}
              className="text-[11px] text-slate-400 hover:text-slate-200"
            >
              Refresh
            </button>
          </div>
          {logs.length === 0 ? (
            <p className="text-xs text-slate-500">No actions recorded yet.</p>
          ) : (
            <ul className="space-y-2">
              {logs.map((entry, idx) => {
                const badge = statusBadge(entry);
                return (
                  <li
                    key={entry.id ?? `${entry.timestamp}-${entry.tool_name}-${idx}`}
                    className="rounded-lg border border-slate-800/80 bg-slate-900/60 p-2 text-xs"
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="truncate font-mono text-[11px] font-semibold text-slate-100">
                        {formatLogTime(entry.timestamp)} {entry.tool_name}
                      </span>
                    </div>
                    {entry.summary && (
                      <p className="mt-0.5 line-clamp-2 text-[11px] text-slate-300">
                        {entry.summary}
                      </p>
                    )}
                    <p className={`mt-1 font-mono text-[10px] ${badge.colorClass}`}>
                      {badge.label}
                    </p>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      ) : activeTab === "memory" ? (
        <div
          role="tabpanel"
          aria-label="Memory"
          className="min-h-0 flex-1 overflow-y-auto p-3"
        >
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
              Saved Facts
            </span>
            <button
              type="button"
              onClick={() => void onRefreshMemory()}
              className="text-[11px] text-slate-400 hover:text-slate-200"
            >
              Refresh
            </button>
          </div>
          {memories.length === 0 ? (
            <p className="text-xs text-slate-500">No saved facts yet.</p>
          ) : (
            <ul className="space-y-2">
              {memories.map((fact) => (
                <li
                  key={fact.id}
                  className="flex items-start justify-between gap-2 rounded-lg border border-slate-800/80 bg-slate-900/60 p-2 text-xs"
                >
                  <span className="flex min-w-0 flex-1 items-start gap-1.5 break-words text-slate-200">
                    <span aria-hidden="true" className="text-sky-400">
                      •
                    </span>
                    <span>{fact.content}</span>
                  </span>
                  <button
                    type="button"
                    aria-label={`Delete fact: ${fact.content}`}
                    onClick={() => void onDeleteMemory(fact.id)}
                    className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-slate-400 transition hover:bg-rose-500/20 hover:text-rose-300"
                  >
                    ✕
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      ) : (
        <div
          role="tabpanel"
          aria-label="Chats"
          className="min-h-0 flex-1 overflow-y-auto p-3"
        >
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
              Conversations
            </span>
            <button
              type="button"
              onClick={() => void onRefreshSessions()}
              className="text-[11px] text-slate-400 hover:text-slate-200"
            >
              Refresh
            </button>
          </div>
          {sessions.length === 0 ? (
            <p className="text-xs text-slate-500">No saved chats yet.</p>
          ) : (
            <ul className="space-y-2">
              {sessions.map((session) => {
                const isActive = session.id === activeSessionId;
                const label = session.title?.trim() || "New chat";
                const msgLabel = session.message_count === 1 ? "msg" : "msgs";
                return (
                  <li
                    key={session.id}
                    className={`flex items-start justify-between gap-2 rounded-lg border p-2 text-xs transition ${
                      isActive
                        ? "border-sky-500/50 bg-sky-500/10"
                        : "border-slate-800/80 bg-slate-900/60 hover:border-slate-700"
                    }`}
                  >
                    <button
                      type="button"
                      disabled={busy}
                      aria-current={isActive ? "true" : undefined}
                      onClick={() => void onSelectSession(session.id)}
                      className="min-w-0 flex-1 text-left disabled:cursor-not-allowed disabled:opacity-60"
                    >
                      <div className="flex items-center gap-1.5">
                        {isActive && (
                          <span
                            aria-hidden="true"
                            className="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-400"
                          />
                        )}
                        <span
                          className={`truncate font-medium ${
                            isActive ? "text-sky-100" : "text-slate-200"
                          }`}
                        >
                          {label}
                        </span>
                      </div>
                      <p className="mt-0.5 font-mono text-[10px] text-slate-400">
                        {session.message_count} {msgLabel} · {formatSessionTime(session.updated_at)}
                      </p>
                    </button>
                    <button
                      type="button"
                      aria-label={`Delete chat: ${label}`}
                      disabled={busy && isActive}
                      onClick={() => void onDeleteSession(session.id)}
                      className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-slate-400 transition hover:bg-rose-500/20 hover:text-rose-300 disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      ✕
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </aside>
  );
}
