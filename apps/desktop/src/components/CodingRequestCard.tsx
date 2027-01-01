import { useEffect, useState } from "react";
import { computeRemainingSeconds } from "../lib/confirm";
import type { CodingActions, CodingAnswer, CodingJobRecord, CodingRequest } from "../lib/types";
import { BUTTON_CLASS, INPUT_CLASS } from "./settingsStyles";

type Answers = Record<string, { picked: string[]; typed: string }>;
const NO_ANSWER = { picked: [], typed: "" };

/** Shows what a coding agent is waiting for, in full, and sends back the user's answer. */
export function CodingRequestCard({
  job,
  request,
  onAnswer,
}: {
  job: CodingJobRecord;
  request: CodingRequest;
  onAnswer: CodingActions["answer"];
}) {
  const [answers, setAnswers] = useState<Answers>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [seconds, setSeconds] = useState(() => computeRemainingSeconds(request.expires_at));

  useEffect(() => {
    const timer = setInterval(() => setSeconds(computeRemainingSeconds(request.expires_at)), 5_000);
    return () => clearInterval(timer);
  }, [request.expires_at]);

  const send = async (answer: Omit<CodingAnswer, "request_id">) => {
    setBusy(true);
    setError(null);
    try {
      await onAnswer(job.id, { request_id: request.id, ...answer });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  };
  const change = (key: string, next: Partial<Answers[string]>) =>
    setAnswers((prev) => ({ ...prev, [key]: { ...(prev[key] ?? NO_ANSWER), ...next } }));
  const given = Object.fromEntries(
    request.questions.map(({ key }) => {
      const { picked, typed } = answers[key] ?? NO_ANSWER;
      return [key, typed.trim() ? [...picked, typed.trim()] : picked];
    }),
  );
  const complete = request.questions.every(({ key }) => given[key].length > 0);

  return (
    <div
      role="region"
      aria-label={`${job.agent} is waiting for you`}
      className="mt-3 rounded-lg border border-amber-400/50 bg-amber-950/25 p-3 text-xs text-slate-200"
    >
      <h3 className="break-words font-semibold text-slate-100">{request.title}</h3>
      {request.warnings.map((warning) => (
        <p key={warning} className="mt-1 text-amber-200">
          <span aria-hidden="true">⚠ </span>
          {warning}
        </p>
      ))}
      {request.detail && (
        <pre className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap break-all rounded-md border border-slate-700 bg-slate-950/80 p-2 font-mono text-[11px] text-slate-100">
          {request.detail}
        </pre>
      )}
      {request.folder && (
        <p className="mt-1 break-all text-[11px] text-slate-400">In {request.folder}</p>
      )}
      {request.reason && (
        <p className="mt-1 break-words text-[11px] text-slate-400">
          {job.agent} says: “{request.reason}”
        </p>
      )}
      {request.questions.map((question) => {
        const { picked, typed } = answers[question.key] ?? NO_ANSWER;
        return (
          <fieldset key={question.key} className="mt-2 space-y-1.5" disabled={busy}>
            <legend className="whitespace-pre-wrap break-words text-slate-100">{question.text}</legend>
            {question.choices.map((choice) => (
              <label key={choice.value} className="flex items-start gap-2">
                <input
                  type={question.several ? "checkbox" : "radio"}
                  name={`${request.id}-${question.key}`}
                  className="mt-0.5"
                  checked={picked.includes(choice.value)}
                  onChange={() =>
                    question.several
                      ? change(question.key, {
                          picked: picked.includes(choice.value)
                            ? picked.filter((value) => value !== choice.value)
                            : [...picked, choice.value],
                        })
                      : change(question.key, { picked: [choice.value], typed: "" })
                  }
                />
                <span className="min-w-0 break-words">
                  {choice.label}
                  {choice.description && (
                    <span className="block text-[11px] text-slate-400">{choice.description}</span>
                  )}
                </span>
              </label>
            ))}
            {question.free && (
              <textarea
                aria-label={`Your own answer to: ${question.text}`}
                placeholder={question.choices.length > 0 ? "Or type your own answer" : "Your answer"}
                rows={2}
                value={typed}
                onChange={(event) =>
                  change(
                    question.key,
                    question.several
                      ? { typed: event.target.value }
                      : { typed: event.target.value, picked: [] },
                  )
                }
                className={INPUT_CLASS}
              />
            )}
          </fieldset>
        );
      })}
      {error && (
        <p role="alert" className="mt-2 text-rose-300">
          {error}
        </p>
      )}
      <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
        <span className="mr-auto text-[11px] text-slate-400">
          Waits {Math.max(1, Math.ceil(seconds / 60))} more min
        </span>
        <button
          type="button"
          disabled={busy}
          onClick={() => void send({ allow: false })}
          className={BUTTON_CLASS}
        >
          {request.kind === "question" ? "Don't answer" : "Deny"}
        </button>
        {request.kind === "permission" ? (
          <>
            <button
              type="button"
              disabled={busy}
              title="Allows exactly this again until the agent stops"
              onClick={() => void send({ allow: true, for_job: true })}
              className={BUTTON_CLASS}
            >
              Allow for this job
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void send({ allow: true })}
              className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
            >
              Allow once
            </button>
          </>
        ) : (
          <button
            type="button"
            disabled={busy || !complete}
            onClick={() => void send({ allow: true, answers: given })}
            className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            Answer
          </button>
        )}
      </div>
    </div>
  );
}
