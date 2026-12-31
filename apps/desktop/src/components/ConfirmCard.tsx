import { useEffect, useState } from "react";
import { computeRemainingSeconds, formatArgsPreview } from "../lib/confirm";
import type { ConfirmRequest } from "../lib/types";

export interface ConfirmCardProps {
  request: ConfirmRequest;
  onResolve: (requestId: string, approved: boolean) => void | Promise<void>;
}

/** Inline confirmation card displayed inside the HUD chat panel for CONFIRM-tier tools. */
export function ConfirmCard({ request, onResolve }: ConfirmCardProps) {
  const [remainingSeconds, setRemainingSeconds] = useState<number>(() =>
    computeRemainingSeconds(request.expires_at),
  );

  useEffect(() => {
    setRemainingSeconds(computeRemainingSeconds(request.expires_at));
    const timer = setInterval(() => {
      setRemainingSeconds(computeRemainingSeconds(request.expires_at));
    }, 250);
    return () => clearInterval(timer);
  }, [request]);

  const argsPreview = formatArgsPreview(request.args_redacted, 4);

  return (
    <div
      role="region"
      aria-label={`Confirm ${request.tool_name}`}
      className={`rounded-xl border p-3 shadow-lg backdrop-blur-md ${
        request.destructive
          ? "border-rose-400/60 bg-rose-950/35"
          : "border-amber-400/50 bg-amber-950/25"
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5 text-xs font-semibold">
            <span
              aria-hidden="true"
              className={request.destructive ? "text-rose-400" : "text-amber-400"}
            >
              ⚠
            </span>
            <span className="font-mono text-slate-100">
              Confirm: {request.tool_name}
            </span>
            {request.destructive && (
              <span className="rounded bg-rose-500/25 px-1.5 py-0.5 text-[10px] font-bold uppercase text-rose-200">
                Destructive
              </span>
            )}
          </div>
          <p className="mt-1 text-xs text-slate-200">{request.summary}</p>
          {argsPreview && (
            <p className="mt-1 break-all font-mono text-[11px] text-slate-400">
              {argsPreview}
            </p>
          )}
        </div>
        <span
          aria-label="Confirmation countdown"
          className="shrink-0 rounded-md bg-slate-900/90 px-2 py-0.5 font-mono text-[11px] text-amber-300"
        >
          {remainingSeconds}s
        </span>
      </div>

      <div className="mt-2.5 flex items-center justify-end gap-2">
        <button
          type="button"
          onClick={() => void onResolve(request.request_id, false)}
          className="rounded-lg border border-slate-700 bg-slate-800/90 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
        >
          Deny
        </button>
        <button
          type="button"
          onClick={() => void onResolve(request.request_id, true)}
          className={`rounded-lg px-3 py-1 text-xs font-semibold text-white transition ${
            request.destructive
              ? "bg-rose-600 hover:bg-rose-500"
              : "bg-emerald-600 hover:bg-emerald-500"
          }`}
        >
          Allow
        </button>
      </div>
    </div>
  );
}
