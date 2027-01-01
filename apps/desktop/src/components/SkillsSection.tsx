import { useCallback, useEffect, useState } from "react";
import type { SkillActions, SkillInfo, SkillReview } from "../lib/types";
import { BUTTON_CLASS } from "./settingsStyles";

const SOURCES: Record<SkillInfo["source"], string> = {
  alfred: "Added by you",
  agents: "From ~/.agents/skills",
  claude: "From ~/.claude/skills",
  "built-in": "Comes with Alfred",
};

/** Settings section for reviewing skills and turning them on or off. Changes apply at once. */
export function SkillsSection({
  skills,
  actions,
}: {
  skills: SkillInfo[];
  actions: SkillActions;
}) {
  const [review, setReview] = useState<SkillReview | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const run = useCallback(async (action: () => Promise<void>) => {
    setBusy(true);
    setFailure(null);
    try {
      await action();
    } catch (err) {
      setFailure(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    void run(actions.refresh);
  }, [actions, run]);

  const show = (id: string) =>
    run(async () => {
      setReview(null);
      setReview(await actions.review(id));
    });
  const reviewed = review && skills.find((skill) => skill.id === review.id);

  const alert = failure && (
    <p role="alert" className="text-rose-300">
      {failure}
    </p>
  );

  if (review && reviewed) {
    const canTurnOn = !reviewed.on && !reviewed.problem;
    return (
      <div className="space-y-3 text-xs leading-relaxed text-slate-300">
        <button
          type="button"
          onClick={() => setReview(null)}
          className="text-sky-300 hover:text-sky-200"
        >
          ← All skills
        </button>
        <h4 className="font-mono text-sm font-semibold text-slate-100">{reviewed.name}</h4>
        <p>{reviewed.description}</p>
        {alert}
        {reviewed.problem && <p className="text-amber-300">{reviewed.problem}</p>}
        {canTurnOn && (
          <p className="text-amber-200">
            Alfred will follow these instructions. Turn it on only if you understand and trust
            them. What he does still follows your approval rules.
          </p>
        )}
        {review.too_long && (
          <p className="text-amber-300">
            This is longer than Alfred reads, so he will miss the end. It may be written for a
            different kind of agent.
          </p>
        )}
        <pre
          aria-label="Instructions"
          tabIndex={0}
          className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-slate-800 bg-slate-950/70 p-3 font-mono text-[11px] text-slate-200"
        >
          {review.instructions}
        </pre>
        {review.files.length > 0 && (
          <details>
            <summary className="cursor-pointer text-slate-200">
              Other files ({review.files.length})
            </summary>
            <ul className="mt-1 max-h-32 overflow-y-auto break-all font-mono text-[11px]">
              {review.files.map((file) => (
                <li key={file}>{file}</li>
              ))}
            </ul>
          </details>
        )}
        <div className="flex gap-2">
          {canTurnOn && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  await actions.setOn(review.id, true, review.digest);
                  setReview(null);
                })
              }
              className={BUTTON_CLASS}
            >
              Turn on
            </button>
          )}
          <button
            type="button"
            disabled={busy}
            onClick={() => void run(() => actions.reveal(review.id))}
            className={BUTTON_CLASS}
          >
            Show in Finder
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-4 text-xs leading-relaxed text-slate-300">
      <p>
        Skills are written instructions for particular tasks. Alfred uses one when it fits, or when
        you type <code className="text-sky-300">/</code> and its name. A skill you add stays off
        until you have looked at it.
      </p>
      {alert}
      <ul aria-label="Skills" className="space-y-2">
        {skills.map((skill) => (
          <li
            key={skill.id}
            className="flex items-start justify-between gap-3 rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2"
          >
            <div className="min-w-0">
              <p className="font-mono font-semibold text-slate-100">{skill.name}</p>
              <p className="line-clamp-2">{skill.description}</p>
              <p className="text-[11px] text-slate-400">{SOURCES[skill.source]}</p>
              {skill.problem && <p className="text-[11px] text-amber-300">{skill.problem}</p>}
              {skill.changed.length > 0 && (
                <p className="break-all text-[11px] text-amber-300">
                  Turned off because it changed: {skill.changed.slice(0, 3).join(", ")}
                  {skill.changed.length > 3 && ` and ${skill.changed.length - 3} more`}
                </p>
              )}
              {skill.hidden && (
                <p className="text-[11px] text-amber-300">
                  Not used, because another skill with this name is on.
                </p>
              )}
            </div>
            <div className="flex shrink-0 flex-col items-end gap-1">
              <span className={`text-[11px] ${skill.on ? "text-emerald-300" : "text-slate-400"}`}>
                {skill.on ? "On" : "Off"}
              </span>
              <button
                type="button"
                aria-label={`Look at ${skill.name}`}
                disabled={busy}
                onClick={() => void show(skill.id)}
                className={BUTTON_CLASS}
              >
                Look
              </button>
              {skill.on && (
                <button
                  type="button"
                  aria-label={`Turn off ${skill.name}`}
                  disabled={busy}
                  onClick={() => void run(() => actions.setOn(skill.id, false))}
                  className={BUTTON_CLASS}
                >
                  Turn off
                </button>
              )}
            </div>
          </li>
        ))}
      </ul>
      <button
        type="button"
        disabled={busy}
        onClick={() =>
          void run(async () => {
            const added = await actions.add();
            if (added) {
              setReview(await actions.review(added));
            }
          })
        }
        className={BUTTON_CLASS}
      >
        Add folder…
      </button>
    </div>
  );
}
