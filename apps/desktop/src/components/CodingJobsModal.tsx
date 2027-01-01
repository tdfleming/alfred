import { useEffect, useState } from "react";
import type { CodingActions, CodingJobRecord } from "../lib/types";
import { CodingRequestCard } from "./CodingRequestCard";
import { CodingReviewPanel } from "./CodingReviewPanel";

export interface CodingJobsModalProps {
  connected: boolean;
  jobs: CodingJobRecord[];
  actions: CodingActions;
  activeProject: string | null;
  onClose: () => void;
  onRefresh: () => void | Promise<void>;
  onCancel: (jobId: string) => Promise<void>;
  onOpenInRex: (jobId: string) => Promise<void>;
}

function statusPillClasses(status: string): string {
  switch (status) {
    case "running":
    case "queued":
      return "bg-violet-500/20 text-violet-300 border-violet-500/40";
    case "completed":
      return "bg-emerald-500/15 text-emerald-300 border-emerald-500/35";
    case "failed":
    case "timed_out":
      return "bg-rose-500/15 text-rose-300 border-rose-500/35";
    case "cancelled":
      return "bg-slate-700/60 text-slate-300 border-slate-600/60";
    default:
      return "bg-slate-800 text-slate-300 border-slate-700";
  }
}

function projectBaseName(path: string): string {
  const trimmed = path.replace(/[\\/]+$/, "");
  const parts = trimmed.split(/[\\/]/);
  return parts[parts.length - 1] || path;
}

function extractError(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function minutesSince(started: string | null, now: number): string {
  const minutes = started ? Math.floor((now - Date.parse(started)) / 60_000) : 0;
  return minutes >= 1 ? `${minutes} min` : "under 1 min";
}

/** Modal dialog showing active and recent coding jobs dispatched to agy or claude. */
export function CodingJobsModal({
  connected,
  jobs,
  actions,
  activeProject,
  onClose,
  onRefresh,
  onCancel,
  onOpenInRex,
}: CodingJobsModalProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [now, setNow] = useState(() => Date.now());
  const anyRunning = jobs.some((job) => job.status === "running");

  useEffect(() => {
    if (!anyRunning) {
      return;
    }
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 15_000);
    return () => clearInterval(timer);
  }, [anyRunning]);

  const [reviewId, setReviewId] = useState<string | null>(null);
  const reviewed = jobs.find((job) => job.id === reviewId);
  const [busyJobId, setBusyJobId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const toggleExpand = (jobId: string) => {
    setExpanded((prev) => ({ ...prev, [jobId]: !prev[jobId] }));
  };

  const handleCancel = async (jobId: string) => {
    setError(null);
    setBusyJobId(jobId);
    try {
      await onCancel(jobId);
    } catch (err) {
      setError(extractError(err));
    } finally {
      setBusyJobId(null);
    }
  };

  const handleOpenInRex = async (jobId: string) => {
    setError(null);
    setBusyJobId(jobId);
    try {
      await onOpenInRex(jobId);
    } catch (err) {
      setError(extractError(err));
    } finally {
      setBusyJobId(null);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Coding Jobs"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="flex max-h-[82vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-slate-700/80 bg-slate-900 shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-800 px-5 py-3.5">
          <div className="min-w-0">
            <h2 className="text-sm font-semibold text-slate-100">
              Coding Jobs
            </h2>
            <p className="mt-0.5 truncate text-xs text-slate-400">
              Active project:{" "}
              <span className="font-mono text-slate-200">
                {activeProject ?? "None set"}
              </span>
            </p>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={!connected}
              onClick={() => void onRefresh()}
              className="rounded-lg border border-slate-700 bg-slate-800/80 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              Refresh
            </button>
            <button
              type="button"
              aria-label="Close Coding Jobs"
              onClick={onClose}
              className="rounded-lg border border-slate-700 bg-slate-800/80 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
            >
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="mx-5 mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
            {error}
          </div>
        )}

        {reviewed && (
          <CodingReviewPanel job={reviewed} actions={actions} onBack={() => setReviewId(null)} />
        )}
        <div hidden={reviewed !== undefined} className="min-h-0 flex-1 space-y-2.5 overflow-y-auto px-5 py-4">
          {jobs.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-700/80 bg-slate-950/40 px-4 py-10 text-center text-xs text-slate-400">
              No coding jobs yet. Ask Alfred to plan or delegate a task to{" "}
              <span className="font-mono text-slate-200">agy</span> or{" "}
              <span className="font-mono text-slate-200">claude</span>.
            </div>
          ) : (
            jobs.map((job) => {
              const isExpanded = Boolean(expanded[job.id]);
              const isRunning = job.status === "running" || job.status === "queued";
              const isBusy = busyJobId === job.id;

              return (
                <div
                  key={job.id}
                  className="rounded-xl border border-slate-800 bg-slate-950/65 p-3.5"
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`rounded-full border px-2 py-0.5 text-[11px] font-medium capitalize ${statusPillClasses(job.status)}`}
                        >
                          {isRunning && job.request ? "Waiting for you" : job.status.replace("_", " ")}
                        </span>
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-sky-300">
                          {job.agent}
                        </span>
                        <span className="rounded bg-slate-800/80 px-1.5 py-0.5 text-[11px] text-slate-300">
                          {job.mode}
                        </span>
                        <span
                          title={job.project_path}
                          className="truncate font-mono text-[11px] text-slate-400"
                        >
                          {projectBaseName(job.project_path)}
                        </span>
                      </div>
                      <p className="mt-1.5 line-clamp-2 text-xs text-slate-200">
                        {job.prompt}
                      </p>
                      {isRunning && !job.request && (
                        <p role="status" className="mt-1 truncate font-mono text-[11px] text-violet-200">
                          {job.steps[job.steps.length - 1] ?? "Starting"}… ({minutesSince(job.started_at, now)})
                        </p>
                      )}
                      {!isRunning && job.work_copy && (
                        <p className="mt-1 text-[11px] text-amber-200">
                          Waiting for your review{job.tests && !job.tests.passed && ". The tests failed"}.
                        </p>
                      )}
                      {job.outcome && (
                        <p className="mt-1 text-[11px] text-slate-400">Changes {job.outcome}.</p>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-1.5">
                      {!isRunning && job.work_copy && (
                        <button
                          type="button"
                          disabled={!connected || isBusy}
                          onClick={() => setReviewId(job.id)}
                          className="rounded-md bg-emerald-600 px-2 py-1 text-[11px] font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-50"
                        >
                          Review
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => toggleExpand(job.id)}
                        className="rounded-md border border-slate-700/80 bg-slate-900 px-2 py-1 text-[11px] font-medium text-slate-200 transition hover:bg-slate-800"
                      >
                        {isExpanded ? "Hide" : "Details"}
                      </button>
                      <button
                        type="button"
                        disabled={!connected || isBusy}
                        onClick={() => void handleOpenInRex(job.id)}
                        className="rounded-md border border-sky-500/40 bg-sky-500/10 px-2 py-1 text-[11px] font-medium text-sky-200 transition hover:bg-sky-500/20 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        Open in Rex
                      </button>
                      {isRunning && (
                        <button
                          type="button"
                          disabled={!connected || isBusy}
                          onClick={() => void handleCancel(job.id)}
                          className="rounded-md border border-rose-500/40 bg-rose-500/10 px-2 py-1 text-[11px] font-medium text-rose-200 transition hover:bg-rose-500/20 disabled:cursor-not-allowed disabled:opacity-50"
                        >
                          Cancel
                        </button>
                      )}
                    </div>
                  </div>

                  {isRunning && job.request && (
                    <CodingRequestCard
                      key={job.request.id}
                      job={job}
                      request={job.request}
                      onAnswer={actions.answer}
                    />
                  )}

                  {isExpanded && (
                    <div className="mt-3 space-y-2 border-t border-slate-800/80 pt-2.5 text-[11px]">
                      <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
                        <span>
                          Job:{" "}
                          <code className="font-mono text-slate-200">{job.id}</code>
                        </span>
                        {job.cli_session_id && (
                          <span>
                            Session:{" "}
                            <code className="font-mono text-slate-200">
                              {job.cli_session_id}
                            </code>
                          </span>
                        )}
                        {job.rex_block_id && (
                          <span>
                            Rex Block:{" "}
                            <code className="font-mono text-slate-200">
                              {job.rex_block_id}
                            </code>
                          </span>
                        )}
                        {job.exit_code !== null && (
                          <span>
                            Exit:{" "}
                            <code className="font-mono text-slate-200">
                              {job.exit_code}
                            </code>
                          </span>
                        )}
                      </div>

                      {job.steps.length > 0 && (
                        <ol
                          aria-label="Steps"
                          className="max-h-40 list-inside list-decimal overflow-auto rounded-lg border border-slate-800 bg-slate-900/90 p-2.5 font-mono text-slate-300"
                        >
                          {job.steps.map((step, index) => (
                            <li key={index} className="break-words">{step}</li>
                          ))}
                        </ol>
                      )}

                      {job.error && (
                        <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded-lg border border-rose-500/30 bg-rose-950/30 p-2.5 font-mono text-[11px] text-rose-200">
                          {job.error}
                        </pre>
                      )}

                      {job.output && (
                        <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded-lg border border-slate-800 bg-slate-900/90 p-2.5 font-mono text-[11px] text-slate-200">
                          {job.output}
                        </pre>
                      )}

                      {!job.error && !job.output && (
                        <p className="text-slate-500">
                          {isRunning ? "Running…" : "No output recorded."}
                        </p>
                      )}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
