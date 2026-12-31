import emblemUrl from "../assets/alfred-emblem.webp";
import type { AlfredState, EffortMode, SplashStatus } from "../lib/types";

export interface HudHeaderProps {
  connected: boolean;
  state: AlfredState;
  splash: SplashStatus | null;
  effortMode: EffortMode;
  onEffortChange: (mode: EffortMode) => void | Promise<void>;
  onCollapseToOrb: () => void;
  onNewChat?: () => void | Promise<void>;
  newChatDisabled?: boolean;
  mcpConnectedCount?: number;
  mcpTotalCount?: number;
  onOpenMcp?: () => void;
  runningJobsCount?: number;
  onOpenJobs?: () => void;
  updateVersion?: string | null;
  onOpenUpdates?: () => void;
  onOpenSettings?: () => void;
}

const EFFORT_OPTIONS: { value: EffortMode; label: string }[] = [
  { value: "auto", label: "Auto" },
  { value: "low", label: "Low" },
  { value: "high", label: "High" },
  { value: "xhigh", label: "XHigh" },
];

function stateDotColor(connected: boolean, state: AlfredState): string {
  if (!connected || state === "offline") {
    return "bg-slate-500";
  }
  if (state === "stopped") {
    return "bg-rose-400";
  }
  if (state === "awaiting_confirmation") {
    return "bg-amber-400 animate-pulse";
  }
  if (state === "listening" || state === "speaking") {
    return "bg-emerald-400 animate-pulse";
  }
  if (state === "thinking") {
    return "bg-violet-400 animate-pulse";
  }
  return "bg-sky-400";
}

/** Top HUD bar with Alfred status, Splash model/vision badge, Effort selector, and Orb collapse. */
export function HudHeader({
  connected,
  state,
  splash,
  effortMode,
  onEffortChange,
  onCollapseToOrb,
  onNewChat,
  newChatDisabled,
  mcpConnectedCount = 0,
  mcpTotalCount = 0,
  onOpenMcp,
  runningJobsCount = 0,
  onOpenJobs,
  updateVersion,
  onOpenUpdates,
  onOpenSettings,
}: HudHeaderProps) {
  const modelName = splash?.model || "Qwen4-35B-A3B";
  const isSplashOnline = Boolean(splash?.online);

  return (
    <header className="flex h-12 shrink-0 items-center justify-between gap-3 whitespace-nowrap border-b border-slate-800/80 bg-slate-950/75 px-4 backdrop-blur-xl">
      <div className="flex min-w-0 items-center gap-3">
        <div className="flex shrink-0 items-center gap-2">
          <img src={emblemUrl} alt="" className="h-9 w-9" />
          <span
            aria-hidden="true"
            className={`h-2.5 w-2.5 rounded-full ${stateDotColor(connected, state)}`}
          />
          <span className="text-xs font-bold tracking-[0.2em] text-slate-100">
            ALFRED
          </span>
        </div>

        <div
          title={splash?.error ?? modelName}
          className="flex min-w-0 items-center gap-1.5 rounded-full border border-slate-800 bg-slate-900/80 px-2.5 py-1 text-xs"
        >
          <span className="hidden text-slate-400 min-[960px]:inline">Splash:</span>
          <span className="truncate font-mono font-medium text-slate-100">{modelName}</span>
          {isSplashOnline ? (
            splash?.vision ? (
              <span className="hidden rounded bg-emerald-500/15 px-1.5 py-0.5 text-[11px] font-medium text-emerald-300 min-[960px]:inline">
                [Vision ✓]
              </span>
            ) : (
              <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
                [Text]
              </span>
            )
          ) : (
            <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[11px] font-medium text-rose-300">
              Offline
            </span>
          )}
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-2 min-[960px]:gap-3">
        {updateVersion && onOpenUpdates && (
          <button
            type="button"
            title={`Alfred ${updateVersion} is available`}
            onClick={onOpenUpdates}
            className="rounded-lg border border-sky-500/60 bg-sky-500/15 px-2.5 py-1 text-xs font-medium text-sky-200 transition hover:bg-sky-500/25 hover:text-white"
          >
            Update
          </button>
        )}

        {onOpenJobs && (
          <button
            type="button"
            aria-label="Coding Jobs"
            title="View coding agent jobs"
            onClick={onOpenJobs}
            className="flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-violet-500/60 hover:bg-slate-800 hover:text-white"
          >
            {runningJobsCount > 0 && (
              <span
                aria-hidden="true"
                className="h-1.5 w-1.5 animate-pulse rounded-full bg-violet-400"
              />
            )}
            <span>
              {runningJobsCount > 0 ? `Jobs (${runningJobsCount})` : "Jobs"}
            </span>
          </button>
        )}

        {onOpenMcp && (
          <button
            type="button"
            aria-label="MCP Integrations"
            title="Manage MCP servers"
            onClick={onOpenMcp}
            className="flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-sky-500/60 hover:bg-slate-800 hover:text-white"
          >
            {mcpConnectedCount > 0 && (
              <span
                aria-hidden="true"
                className="h-1.5 w-1.5 rounded-full bg-emerald-400"
              />
            )}
            <span>{mcpTotalCount > 0 ? `MCP (${mcpTotalCount})` : "MCP"}</span>
          </button>
        )}

        {onNewChat && (
          <button
            type="button"
            aria-label="New Chat"
            title="Start a new chat"
            disabled={!connected || Boolean(newChatDisabled)}
            onClick={() => void onNewChat()}
            className="rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-sky-500/60 hover:bg-slate-800 hover:text-white disabled:cursor-not-allowed disabled:opacity-50"
          >
            + New
          </button>
        )}

        <label className="flex items-center gap-2 text-xs text-slate-400">
          <span className="hidden min-[960px]:inline">Effort:</span>
          <select
            aria-label="Reasoning Effort"
            value={effortMode}
            disabled={!connected}
            onChange={(e) => void onEffortChange(e.target.value as EffortMode)}
            className="rounded-lg border border-slate-700/80 bg-slate-900/90 px-2 py-1 text-xs font-medium text-slate-100 outline-none transition focus:border-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {EFFORT_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        {onOpenSettings && (
          <button
            type="button"
            title="Settings (⌘,)"
            onClick={onOpenSettings}
            className="rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-sky-500/60 hover:bg-slate-800 hover:text-white"
          >
            Settings
          </button>
        )}

        <button
          type="button"
          onClick={onCollapseToOrb}
          title="Collapse to Orb (Esc)"
          className="rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-sky-500/60 hover:bg-slate-800 hover:text-white"
        >
          ↙ Orb
        </button>
      </div>
    </header>
  );
}
