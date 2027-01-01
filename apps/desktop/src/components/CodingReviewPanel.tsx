import { useCallback, useEffect, useState } from "react";
import type { CodingActions, CodingJobRecord, CodingReview } from "../lib/types";
import { BUTTON_CLASS, INPUT_CLASS } from "./settingsStyles";

const LONG_FILE_LINES = 400;

/** Finds the part of a diff about one file. A file that became a link has two. */
function partFor(diff: string[], path: string): string {
  return diff.filter((part) => part.startsWith(`diff --git a/${path} b/${path}\n`)).join("");
}

function lineClass(line: string): string {
  if (line.startsWith("+")) return "bg-emerald-500/10 text-emerald-200";
  if (line.startsWith("-")) return "bg-rose-500/10 text-rose-200";
  return line.startsWith("@@") ? "text-sky-300" : "text-slate-300";
}

function FileDiff({ text }: { text: string }) {
  const lines = text.replace(/\n$/, "").split("\n");
  const start = lines.findIndex((line) => line.startsWith("@@"));
  const shown = start === -1 ? lines.slice(1) : lines.slice(start);
  return (
    <pre className="max-h-96 overflow-auto p-2 font-mono text-[11px] leading-relaxed">
      {shown.map((line, index) => (
        <div key={index} className={`w-max min-w-full whitespace-pre px-1 ${lineClass(line)}`}>
          {line || " "}
        </div>
      ))}
    </pre>
  );
}

function megabytes(bytes: number): string {
  const size = bytes / 1_000_000;
  return size < 1 ? "under 1 MB" : `${Math.round(size).toLocaleString()} MB`;
}

/** Shows what a finished job really changed, and lets the user use it, send it back or drop it. */
export function CodingReviewPanel({
  job,
  actions,
  onBack,
}: {
  job: CodingJobRecord;
  actions: CodingActions;
  onBack: () => void;
}) {
  const [review, setReview] = useState<CodingReview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [comment, setComment] = useState<string | null>(null);
  const [discarding, setDiscarding] = useState(false);

  const running = job.status === "running" || job.status === "queued";

  useEffect(() => {
    if (running || job.outcome) {
      return;
    }
    let active = true;
    setReview(null);
    setError(null);
    actions
      .review(job.id)
      .then((found) => active && setReview(found))
      .catch((err) => active && setError(err instanceof Error ? err.message : String(err)));
    return () => {
      active = false;
    };
  }, [actions, job.id, job.outcome, job.snapshot, running]);

  const act = useCallback(async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
      setComment(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      setDiscarding(false);
    }
  }, []);

  const parts = review ? review.diff.split(/^(?=diff --git )/m) : [];
  const nothing = review !== null && review.files.length === 0;

  return (
    <div className="flex min-h-0 flex-1 flex-col text-xs text-slate-300">
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4">
        <button type="button" onClick={onBack} className="text-sky-300 hover:underline">
          ← All jobs
        </button>
        <p className="whitespace-pre-wrap break-words text-slate-100">{job.prompt}</p>
        {job.error && (
          <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded-lg border border-rose-500/30 bg-rose-950/30 p-2.5 font-mono text-[11px] text-rose-200">
            {job.error}
          </pre>
        )}
        {job.output && (
          <section aria-label={`What ${job.agent} says`}>
            <h3 className="font-semibold text-slate-100">
              What {job.agent} says it did{" "}
              <span className="font-normal text-slate-400">(not checked)</span>
            </h3>
            <p className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words">{job.output}</p>
          </section>
        )}
        {running && <p role="status">{job.steps[job.steps.length - 1] ?? "Starting"}…</p>}
        {job.outcome === "used" && (
          <p role="status" className="text-emerald-300">
            These changes are in your project, uncommitted. The copy was deleted.
          </p>
        )}
        {job.outcome === "discarded" && <p role="status">Discarded. The copy was deleted.</p>}
        {error && (
          <p role="alert" className="whitespace-pre-wrap text-rose-300">
            {error}
          </p>
        )}

        {review && !running && !job.outcome && (
          <>
            {review.warnings.map((warning) => (
              <p key={warning} className="text-amber-200">
                <span aria-hidden="true">⚠ </span>
                {warning}
              </p>
            ))}
            <section aria-label="Tests">
              <h3 className="font-semibold text-slate-100">Tests, run by Alfred</h3>
              {review.tests ? (
                <details open={!review.tests.passed}>
                  <summary className={review.tests.passed ? "text-emerald-300" : "text-rose-300"}>
                    {review.tests.passed ? "Passed" : "Failed"}:{" "}
                    <code className="font-mono">{review.tests.command}</code>
                  </summary>
                  <pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap rounded-lg border border-slate-800 bg-slate-950/60 p-2 font-mono text-[11px]">
                    {review.tests.output || "No output."}
                  </pre>
                </details>
              ) : (
                <p>
                  {review.test_command
                    ? "Not run, because the job didn't finish."
                    : "Not run. Add a test command for this project in Settings, under Coding."}
                </p>
              )}
            </section>
            <section aria-label="Changes">
              <h3 className="font-semibold text-slate-100">
                {nothing
                  ? "No files were changed"
                  : `${review.files.length} file${review.files.length === 1 ? "" : "s"} changed`}
              </h3>
              <p className="text-[11px] text-slate-400">
                Files that git ignores aren't included. The copy uses {megabytes(review.bytes)}.
              </p>
              {review.files.map((file) => {
                const part = partFor(parts, file.path);
                const lines = (file.added ?? 0) + (file.removed ?? 0);
                return (
                  <details
                    key={file.path}
                    open={review.files.length <= 20 && lines <= LONG_FILE_LINES}
                    className="mt-2 rounded-lg border border-slate-800 bg-slate-950/60"
                  >
                    <summary className="cursor-pointer break-all px-2 py-1.5">
                      <span className="font-mono text-slate-100">{file.path}</span>{" "}
                      <span className="text-slate-400">{file.change}</span>{" "}
                      {file.added !== null && (
                        <>
                          <span className="text-emerald-300">+{file.added}</span>{" "}
                          <span className="text-rose-300">−{file.removed}</span>
                        </>
                      )}
                    </summary>
                    {part ? (
                      <FileDiff text={part} />
                    ) : (
                      <p className="px-2 pb-2">This file can't be shown here.</p>
                    )}
                  </details>
                );
              })}
              {review.diff_cut && (
                <p className="mt-2 text-amber-200">
                  <span aria-hidden="true">⚠ </span>
                  This is too long to show in full. Open it in Rex to see the rest.
                </p>
              )}
            </section>
          </>
        )}
      </div>

      {!running && !job.outcome && (
        <div className="shrink-0 space-y-2 border-t border-slate-800 px-5 py-3">
          {comment !== null && (
            <textarea
              aria-label="What should change?"
              placeholder={`What should ${job.agent} change?`}
              rows={3}
              value={comment}
              onChange={(event) => setComment(event.target.value)}
              className={INPUT_CLASS}
            />
          )}
          {discarding && (
            <p className="text-amber-200">
              Delete the copy and everything {job.agent} did in it? This can't be undone.
            </p>
          )}
          <div className="flex flex-wrap justify-end gap-2">
            {discarding ? (
              <>
                <button type="button" disabled={busy} onClick={() => setDiscarding(false)} className={BUTTON_CLASS}>
                  Keep
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void act(() => actions.discard(job.id))}
                  className="rounded-lg bg-rose-700 px-3 py-1.5 font-semibold text-white hover:bg-rose-600 disabled:opacity-50"
                >
                  Delete
                </button>
              </>
            ) : comment !== null ? (
              <>
                <button type="button" disabled={busy} onClick={() => setComment(null)} className={BUTTON_CLASS}>
                  Back
                </button>
                <button
                  type="button"
                  disabled={busy || !comment.trim()}
                  onClick={() => void act(() => actions.sendBack(job.id, comment.trim()))}
                  className="rounded-lg bg-sky-600 px-3 py-1.5 font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
                >
                  Send
                </button>
              </>
            ) : (
              <>
                <button
                  type="button"
                  disabled={busy}
                  title="Looks at the copy as it is now, and runs the tests"
                  onClick={() => void act(() => actions.checkAgain(job.id))}
                  className={`${BUTTON_CLASS} mr-auto`}
                >
                  Check again
                </button>
                <button type="button" disabled={busy} onClick={() => setDiscarding(true)} className={BUTTON_CLASS}>
                  Discard
                </button>
                <button type="button" disabled={busy} onClick={() => setComment("")} className={BUTTON_CLASS}>
                  Send back…
                </button>
                <button
                  type="button"
                  disabled={busy || !review || nothing}
                  onClick={() => review && void act(() => actions.use(job.id, review.snapshot))}
                  className="rounded-lg bg-emerald-600 px-3 py-1.5 font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
                >
                  Use these changes
                </button>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
