import type {
  PermissionKind,
  PermissionsStatus,
  TelemetrySnapshot,
  VoiceOption,
} from "../lib/types";

export interface TelemetryRailProps {
  telemetry: TelemetrySnapshot | null;
  permissions: PermissionsStatus | null;
  voiceEnabled: boolean;
  connected: boolean;
  ttsVoice?: string;
  ttsEngine?: string;
  availableVoices?: VoiceOption[];
  onToggleVoice: () => void | Promise<void>;
  onTriggerListen: () => void | Promise<void>;
  onVoiceChange?: (voice: string) => void | Promise<void>;
  onPreviewVoice?: () => void | Promise<void>;
  onEmergencyStop: () => void | Promise<void>;
  onRequestPermission?: (permission: PermissionKind) => void | Promise<void>;
}

function formatGb(value: number): string {
  if (!Number.isFinite(value)) {
    return "--";
  }
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1);
}

function clampPercent(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.max(0, Math.min(100, value));
}

function missingPermissionLabels(permissions: PermissionsStatus): string[] {
  const missing: string[] = [];
  if (!permissions.microphone) missing.push("Microphone");
  if (!permissions.accessibility) missing.push("Accessibility");
  if (!permissions.screen_recording) missing.push("Screen Recording");
  return missing;
}

/** Left HUD rail showing live Mac telemetry, macOS TCC permissions, and voice/stop controls. */
export function TelemetryRail({
  telemetry,
  permissions,
  voiceEnabled,
  connected,
  ttsVoice,
  ttsEngine,
  availableVoices = [],
  onToggleVoice,
  onTriggerListen,
  onVoiceChange,
  onPreviewVoice,
  onEmergencyStop,
  onRequestPermission,
}: TelemetryRailProps) {
  const cpuPct = telemetry ? Math.round(telemetry.cpu_percent) : null;
  const ramPct =
    telemetry && telemetry.ram_total_gb > 0
      ? clampPercent((telemetry.ram_used_gb / telemetry.ram_total_gb) * 100)
      : 0;
  const batPct =
    telemetry && telemetry.battery_percent !== null
      ? Math.round(telemetry.battery_percent)
      : null;

  const tccItems: {
    kind: PermissionKind;
    label: string;
    fullName: string;
    granted: boolean;
  }[] = [
    {
      kind: "microphone",
      label: "Mic",
      fullName: "Microphone",
      granted: permissions?.microphone ?? false,
    },
    {
      kind: "accessibility",
      label: "Access.",
      fullName: "Accessibility",
      granted: permissions?.accessibility ?? false,
    },
    {
      kind: "screen_recording",
      label: "Screen",
      fullName: "Screen Recording",
      granted: permissions?.screen_recording ?? false,
    },
  ];

  const missingLabels = permissions ? missingPermissionLabels(permissions) : [];
  const hasMissingTcc = permissions !== null && missingLabels.length > 0;

  return (
    <aside className="flex w-56 shrink-0 flex-col justify-between border-r border-slate-800/80 bg-slate-950/60 p-3.5 backdrop-blur-xl">
      <div className="space-y-5">
        {/* SYSTEM TELEMETRY */}
        <section aria-label="System telemetry">
          <h2 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
            System
          </h2>
          <div className="mt-2.5 space-y-2.5 text-xs">
            <div>
              <div className="flex items-center justify-between text-slate-300">
                <span>CPU</span>
                <span className="font-mono text-slate-100">
                  {cpuPct !== null ? `${cpuPct}%` : "--%"}
                </span>
              </div>
              <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                <div
                  className="h-full rounded-full bg-sky-400 transition-all duration-300"
                  style={{ width: `${cpuPct !== null ? clampPercent(cpuPct) : 0}%` }}
                />
              </div>
            </div>

            <div>
              <div className="flex items-center justify-between text-slate-300">
                <span>RAM</span>
                <span className="font-mono text-slate-100">
                  {telemetry
                    ? `${formatGb(telemetry.ram_used_gb)}/${formatGb(telemetry.ram_total_gb)} GB`
                    : "--/-- GB"}
                </span>
              </div>
              <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                <div
                  className="h-full rounded-full bg-indigo-400 transition-all duration-300"
                  style={{ width: `${ramPct}%` }}
                />
              </div>
            </div>

            {batPct !== null && (
              <div>
                <div className="flex items-center justify-between text-slate-300">
                  <span>BAT</span>
                  <span className="font-mono text-slate-100">{batPct}%</span>
                </div>
                <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                  <div
                    className={`h-full rounded-full transition-all duration-300 ${
                      batPct < 20 ? "bg-amber-400" : "bg-emerald-400"
                    }`}
                    style={{ width: `${clampPercent(batPct)}%` }}
                  />
                </div>
              </div>
            )}
          </div>
        </section>

        {/* MACOS TCC PERMISSIONS */}
        <section aria-label="macOS permissions">
          <h2 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
            Permissions
          </h2>
          <div className="mt-2 space-y-1.5 text-xs">
            {tccItems.map((item) => (
              <button
                key={item.kind}
                type="button"
                disabled={!connected || !onRequestPermission}
                onClick={() => void onRequestPermission?.(item.kind)}
                title={
                  item.granted
                    ? `Open ${item.fullName} settings`
                    : `Click to grant ${item.fullName} in System Settings`
                }
                className="flex w-full items-center justify-between rounded-lg border border-slate-800/80 bg-slate-900/60 px-2.5 py-1.5 text-left transition hover:border-slate-600 hover:bg-slate-800/70 disabled:cursor-default disabled:hover:border-slate-800/80 disabled:hover:bg-slate-900/60"
              >
                <span className="text-slate-200">{item.label}</span>
                {permissions === null ? (
                  <span className="font-mono text-[11px] text-slate-500">[?]</span>
                ) : item.granted ? (
                  <span
                    aria-label={`${item.label} granted`}
                    className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-emerald-300"
                  >
                    [✓]
                  </span>
                ) : (
                  <span
                    aria-label={`${item.label} missing`}
                    className="rounded bg-rose-500/20 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-rose-300"
                  >
                    [✕]
                  </span>
                )}
              </button>
            ))}
          </div>

          {hasMissingTcc && (
            <div
              role="note"
              className="mt-2 rounded-lg border border-rose-500/40 bg-rose-950/40 p-2 text-[11px] leading-snug text-rose-200"
            >
              <p className="font-medium text-rose-100">
                Missing: {missingLabels.join(", ")}
              </p>
              <p className="mt-1 text-rose-200/90">
                Click a red pill above to open System Settings → Privacy &amp; Security for Alfred.
              </p>
              {(permissions.instructions ?? []).map((instruction, idx) => (
                <p key={idx} className="mt-1 text-rose-300/80">
                  {instruction}
                </p>
              ))}
            </div>
          )}
        </section>
      </div>

      {/* CONTROLS */}
      <section aria-label="Controls" className="space-y-2 border-t border-slate-800/80 pt-3">
        <h2 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
          Controls
        </h2>
        <button
          type="button"
          disabled={!connected}
          onClick={() => void onToggleVoice()}
          className={`flex w-full items-center justify-between rounded-lg border px-2.5 py-1.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50 ${
            voiceEnabled
              ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-200 hover:bg-emerald-500/25"
              : "border-slate-700 bg-slate-900/90 text-slate-300 hover:bg-slate-800"
          }`}
        >
          <span>Voice: {voiceEnabled ? "ON" : "OFF"}</span>
          <span aria-hidden="true">{voiceEnabled ? "🎤" : "🔇"}</span>
        </button>

        {availableVoices.length > 0 && onVoiceChange && (
          <div className="space-y-1.5 rounded-lg border border-slate-800/80 bg-slate-900/50 p-2">
            <div className="flex items-center justify-between gap-1.5">
              <span
                className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-medium ${
                  ttsEngine === "kokoro"
                    ? "bg-emerald-500/15 text-emerald-300"
                    : "bg-amber-500/15 text-amber-300"
                }`}
              >
                {ttsEngine === "kokoro" ? "Kokoro" : "macOS say"}
              </span>
              {onPreviewVoice && (
                <button
                  type="button"
                  aria-label="Preview Voice"
                  disabled={!connected}
                  onClick={() => void onPreviewVoice()}
                  className="rounded border border-slate-700/80 bg-slate-900 px-1.5 py-0.5 text-[10px] font-medium text-slate-200 transition hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  ▶ Test
                </button>
              )}
            </div>
            <select
              aria-label="Alfred Voice"
              value={ttsVoice ?? availableVoices[0].id}
              disabled={!connected}
              onChange={(e) => void onVoiceChange(e.target.value)}
              className="w-full rounded border border-slate-700/80 bg-slate-950/90 px-1.5 py-1 text-[11px] text-slate-100 outline-none focus:border-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {availableVoices.map((opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        )}

        <button
          type="button"
          disabled={!connected || !voiceEnabled}
          onClick={() => void onTriggerListen()}
          className="w-full rounded-lg border border-slate-800 bg-slate-900/60 px-2.5 py-1 text-left text-[11px] text-slate-400 transition hover:border-slate-700 hover:text-slate-200 disabled:cursor-not-allowed disabled:opacity-60"
        >
          Opt+Space: Listen
        </button>

        <button
          type="button"
          onClick={() => void onEmergencyStop()}
          className="flex w-full items-center justify-center gap-1.5 rounded-lg border border-rose-500/50 bg-rose-600/20 px-2.5 py-1.5 text-xs font-semibold text-rose-200 transition hover:bg-rose-600/35"
        >
          <span aria-hidden="true">🛑</span>
          <span>Stop ⌃⌥Q</span>
        </button>
      </section>
    </aside>
  );
}
