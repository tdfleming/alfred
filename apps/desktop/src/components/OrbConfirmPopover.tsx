import { useEffect, useState } from "react";
import { computeRemainingSeconds, formatArgsPreview, type ResolveConfirm } from "../lib/confirm";
import type { ConfirmRequest } from "../lib/types";

export interface OrbConfirmPopoverProps {
  request: ConfirmRequest | null;
  onResolve: ResolveConfirm;
  /** Opens the HUD, whose larger card has room for longer-lasting choices. */
  onMore: () => void;
}

/** Compact floating Allow/Deny popover displayed beside the Orb for CONFIRM-tier tools. */
export function OrbConfirmPopover({ request, onResolve, onMore }: OrbConfirmPopoverProps) {
  const [remainingSeconds, setRemainingSeconds] = useState<number>(() =>
    request ? computeRemainingSeconds(request.expires_at) : 0,
  );

  useEffect(() => {
    if (!request) {
      return;
    }
    setRemainingSeconds(computeRemainingSeconds(request.expires_at));
    const timer = setInterval(() => {
      setRemainingSeconds(computeRemainingSeconds(request.expires_at));
    }, 250);
    return () => clearInterval(timer);
  }, [request]);

  if (!request) {
    return null;
  }

  const argsPreview = formatArgsPreview(request.args_redacted);

  return (
    <div
      role="dialog"
      aria-label={`Confirm ${request.tool_name}`}
      className={`flex h-full w-full flex-col justify-between rounded-2xl border p-3 text-slate-100 shadow-2xl backdrop-blur-xl ${
        request.destructive
          ? "border-rose-400/60 bg-slate-950/92"
          : "border-amber-400/50 bg-slate-950/90"
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5 text-xs font-semibold tracking-wide">
            <span
              aria-hidden="true"
              className={request.destructive ? "text-rose-400" : "text-amber-400"}
            >
              ⚠
            </span>
            <span className="truncate font-mono text-slate-100">
              {request.message ? "Send this?" : `Confirm: ${request.tool_name}`}
            </span>
            {request.destructive && (
              <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] font-bold uppercase text-rose-300">
                Destructive
              </span>
            )}
          </div>
          <p className="mt-1 line-clamp-2 text-xs text-slate-200">{request.summary}</p>
          {request.needs_review ? (
            <p className="mt-0.5 text-[11px] text-amber-200">
              {request.message
                ? "Choose Review… to read all of it before it is sent."
                : "This may send private data. Choose More… to review it."}
            </p>
          ) : request.note ? (
            <p className="mt-0.5 text-[11px] text-amber-200">{request.note}</p>
          ) : (
            argsPreview && (
              <p className="mt-0.5 truncate font-mono text-[11px] text-slate-400">{argsPreview}</p>
            )
          )}
        </div>
        <span
          aria-label="Confirmation countdown"
          className="shrink-0 rounded-md bg-slate-800/90 px-1.5 py-0.5 font-mono text-[11px] text-amber-300"
        >
          {remainingSeconds}s
        </span>
      </div>

      <div className="mt-2 flex items-center justify-end gap-2">
        <button
          type="button"
          onClick={() => void onResolve(request.request_id, false)}
          className="rounded-lg border border-slate-700 bg-slate-800/90 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
        >
          Deny
        </button>
        {(request.needs_review || (request.options?.length ?? 0) > 0) && (
          <button
            type="button"
            onClick={onMore}
            className="rounded-lg border border-slate-700 bg-slate-800/90 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
          >
            {request.message ? "Review…" : "More…"}
          </button>
        )}
        {!request.needs_review && (
          <button
            type="button"
            onClick={() => void onResolve(request.request_id, true)}
            className={`rounded-lg px-3 py-1 text-xs font-semibold text-white transition ${
              request.destructive
                ? "bg-rose-600 hover:bg-rose-500"
                : "bg-emerald-600 hover:bg-emerald-500"
            }`}
          >
            Allow once
          </button>
        )}
      </div>
    </div>
  );
}
