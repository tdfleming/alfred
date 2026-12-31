import type { UpdateStatus } from "../lib/types";
import { MarkdownContent } from "./MarkdownContent";

export interface UpdateModalProps {
  status: UpdateStatus;
  onCheck: () => void;
  onInstall: () => void;
  onClose: () => void;
}

function headline(status: UpdateStatus): string {
  if (!status.supported) {
    return "Updates are only available in the installed app.";
  }
  switch (status.phase) {
    case "checking":
      return "Checking for updates…";
    case "available":
      return `Alfred ${status.version} is available.`;
    case "installing":
      return `Installing Alfred ${status.version}. Alfred will restart when it is done.`;
    case "up_to_date":
      return "Alfred is up to date.";
    default:
      return "Check for a newer version of Alfred.";
  }
}

/** Dialog for checking for, reviewing, and installing an update. */
export function UpdateModal({ status, onCheck, onInstall, onClose }: UpdateModalProps) {
  const busy = status.phase === "checking" || status.phase === "installing";
  const buttonClass =
    "rounded-lg px-3 py-1.5 text-xs font-semibold text-white transition disabled:cursor-not-allowed disabled:opacity-50";

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Software Update"
      className="absolute inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-md"
    >
      <div className="flex max-h-[85vh] w-full max-w-md flex-col gap-3 rounded-2xl border border-slate-800 bg-slate-900/95 p-5 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-slate-100">Software Update</h2>
            <p className="mt-0.5 text-[11px] text-slate-400">
              Installed version: {status.current_version}
            </p>
          </div>
          <button
            type="button"
            aria-label="Close updates"
            onClick={onClose}
            className="rounded-lg px-2 py-1 text-xs text-slate-400 transition hover:bg-slate-800 hover:text-white"
          >
            ✕
          </button>
        </div>

        <p role="status" className="text-xs text-slate-200">
          {headline(status)}
        </p>
        {status.error && (
          <p
            role="alert"
            className="rounded-lg border border-rose-500/40 bg-rose-950/50 px-3 py-2 text-xs text-rose-200"
          >
            {status.error}
          </p>
        )}
        {status.notes && (
          <div className="min-h-0 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950/60 p-3 text-xs text-slate-200">
            <MarkdownContent content={status.notes} />
          </div>
        )}

        {status.supported && (
          <div className="flex justify-end gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={onCheck}
              className={`${buttonClass} border border-slate-700 bg-slate-800 hover:bg-slate-700`}
            >
              Check again
            </button>
            {status.version && (
              <button
                type="button"
                disabled={busy}
                onClick={onInstall}
                className={`${buttonClass} bg-sky-600 hover:bg-sky-500`}
              >
                Install and restart
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
