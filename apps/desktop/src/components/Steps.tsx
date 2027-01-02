import { useState } from "react";
import type { ChatStep } from "../lib/types";

const OUTCOMES: Record<string, string> = {
  timeout: "no answer in time",
  cancelled: "stopped",
  blocked: "Alfred's rules don't allow it",
  invalid_arguments: "not tried, because details were wrong",
  not_ready: "not tried",
  unavailable: "not available",
  permission_denied: "macOS permission is missing",
};
const APPROVALS: Record<string, string> = {
  user: "you approved it",
  user_changed: "you approved it, after changing something",
  rule: "allowed by a saved rule",
  chat: "allowed for this chat",
};

function declined(step: ChatStep): boolean {
  return step.status === "denied";
}

function failed(step: ChatStep): boolean {
  return !["ok", "running", "denied", "timeout", "cancelled"].includes(step.status);
}

/** Say how a step was decided and how it ended, or nothing if it simply ran. */
function outcome(step: ChatStep): string {
  if (declined(step)) {
    if (step.approval === "rule") return "a saved rule doesn't allow it";
    if (step.approval === "changed") return "not done, because it had changed since you were asked";
    return "you said no";
  }
  const approved = step.status === "timeout" ? "" : (APPROVALS[step.approval] ?? "");
  const ended = OUTCOMES[step.status] ?? (failed(step) ? "failed" : "");
  return [approved, ended].filter(Boolean).join(", but ");
}

function countLine(steps: ChatStep[]): string {
  const count = (test: (step: ChatStep) => boolean, word: string) => {
    const found = steps.filter(test).length;
    return found > 0 ? [`${found} ${word}`] : [];
  };
  return [
    `${steps.length} step${steps.length === 1 ? "" : "s"}`,
    ...count(failed, "failed"),
    ...count(declined, "declined"),
    ...count((step) => step.status === "timeout", "unanswered"),
    ...count((step) => step.status === "cancelled", "stopped"),
  ].join(", ");
}

function shown(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

function Mark({ step }: { step: ChatStep }) {
  if (step.status === "running") {
    return <span aria-label="Running" className="w-3 shrink-0 animate-pulse text-center text-sky-400">•</span>;
  }
  return step.status === "ok" ? (
    <span aria-label="Done" className="w-3 shrink-0 text-center text-emerald-400">✓</span>
  ) : (
    <span aria-label="Not done" className="w-3 shrink-0 text-center text-rose-400">✕</span>
  );
}

function StepLine({ step }: { step: ChatStep }) {
  const [open, setOpen] = useState(false);
  const details = Object.entries(step.arguments);
  const note = outcome(step);
  return (
    <li>
      <button
        type="button"
        aria-expanded={open}
        disabled={step.status === "running"}
        onClick={() => setOpen(!open)}
        className="flex w-full items-baseline gap-1.5 rounded px-1 py-0.5 text-left enabled:hover:bg-slate-800"
      >
        <Mark step={step} />
        <span className="min-w-0 break-words">
          {step.summary || step.name}
          {note && <em className="text-slate-400"> · {note}</em>}
        </span>
      </button>
      {open && (
        <div className="mb-1 ml-5 space-y-1 rounded border border-slate-800 bg-slate-950/70 p-2 text-[10px]">
          <p className="text-slate-500">
            {step.name}
            {step.duration_ms !== null && ` · ${(step.duration_ms / 1000).toFixed(1)} s`}
          </p>
          {details.map(([key, value]) => (
            <p key={key} className="whitespace-pre-wrap break-words">
              <span className="text-slate-500">{key}:</span> {shown(value)}
            </p>
          ))}
          <p className="max-h-40 overflow-y-auto whitespace-pre-wrap break-words text-slate-300">
            {step.kept ? step.result : "What came back was not kept."}
          </p>
        </div>
      )}
    </li>
  );
}

/** What Alfred did for a reply. The list comes from his tools, never from the model's text. */
export function Steps({ steps, working }: { steps: ChatStep[]; working: boolean }) {
  // Open while he works, unless the user chose otherwise.
  const [choice, setChoice] = useState<boolean | null>(null);
  const open = choice ?? working;
  return (
    <div className="mb-1.5 text-[11px]">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setChoice(!open)}
        className="text-sky-300 hover:text-sky-100"
      >
        {open ? "▾" : "▸"} {countLine(steps)}
      </button>
      {open && (
        <ul aria-label="Steps" className="mt-1">
          {steps.map((step, index) => (
            // Some model servers use the same ID again.
            <StepLine key={`${step.id}-${index}`} step={step} />
          ))}
        </ul>
      )}
    </div>
  );
}
