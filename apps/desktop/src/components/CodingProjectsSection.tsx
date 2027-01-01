import { useEffect, useState } from "react";
import type { CodingProject, CodingProjectSettings } from "../lib/types";
import { BUTTON_CLASS, INPUT_CLASS } from "./settingsStyles";

type Draft = { agent: string; setup: string; test: string; minutes: string };

const toDraft = (saved: CodingProjectSettings | undefined): Draft => ({
  agent: saved?.agent ?? "",
  setup: saved?.setup ?? "",
  test: saved?.test ?? "",
  minutes: saved?.minutes ? String(saved.minutes) : "",
});

/** Settings for one coding project: its agent, commands and time limit. */
export function CodingProjectsSection({
  load,
  saved,
  onSave,
}: {
  load: () => Promise<CodingProject[]>;
  saved: Record<string, CodingProjectSettings>;
  onSave: (projects: Record<string, CodingProjectSettings>) => Promise<void>;
}) {
  const [projects, setProjects] = useState<CodingProject[]>([]);
  const [path, setPath] = useState("");
  const [draft, setDraft] = useState<Draft>(toDraft(undefined));
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    load()
      .then((found) => active && setProjects(found))
      .catch((err) => active && setMessage({ ok: false, text: String(err.message ?? err) }));
    return () => {
      active = false;
    };
  }, [load]);

  const project = projects.find((item) => item.path === path);
  const edit = (change: Partial<Draft>) => {
    setDraft((prev) => ({ ...prev, ...change }));
    setMessage(null);
  };
  const suggested = project?.suggested;
  const canSuggest =
    suggested !== undefined &&
    ((suggested.setup !== "" && !draft.setup) || (suggested.test !== "" && !draft.test));

  const save = async () => {
    const next: CodingProjectSettings = {};
    if (draft.agent) next.agent = draft.agent as CodingProjectSettings["agent"];
    if (draft.setup.trim()) next.setup = draft.setup.trim();
    if (draft.test.trim()) next.test = draft.test.trim();
    if (draft.minutes) next.minutes = Number(draft.minutes);
    setBusy(true);
    try {
      const { [path]: _old, ...others } = saved;
      await onSave(Object.keys(next).length > 0 ? { ...others, [path]: next } : others);
      setMessage({ ok: true, text: "Project saved" });
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <fieldset className="space-y-3 border-t border-slate-800 pt-4 text-xs text-slate-300">
      <legend className="sr-only">Project settings</legend>
      <label className="block">
        <span className="font-medium text-slate-200">Settings for one project</span>
        <select
          value={path}
          onChange={(event) => {
            setPath(event.target.value);
            setDraft(toDraft(saved[event.target.value]));
            setMessage(null);
          }}
          className={`${INPUT_CLASS} mt-1`}
        >
          <option value="">Choose a project</option>
          {projects.map((item) => (
            <option key={item.path} value={item.path}>
              {item.name}
              {saved[item.path] ? " (has settings)" : ""}
            </option>
          ))}
        </select>
      </label>
      {path && (
        <>
          <label className="block">
            Agent
            <select
              value={draft.agent}
              onChange={(event) => edit({ agent: event.target.value })}
              className={`${INPUT_CLASS} mt-1`}
            >
              <option value="">The default agent</option>
              <option value="agy">agy</option>
              <option value="claude">claude</option>
            </select>
          </label>
          {(["setup", "test"] as const).map((key) => (
            <label key={key} className="block">
              {key === "setup" ? "Setup command" : "Test command"}
              <input
                type="text"
                spellCheck={false}
                value={draft[key]}
                placeholder={suggested?.[key] ? `For example: ${suggested[key]}` : ""}
                onChange={(event) => edit({ [key]: event.target.value })}
                className={`${INPUT_CLASS} mt-1 font-mono`}
              />
            </label>
          ))}
          <p className="text-[11px] text-slate-400">
            Alfred runs these by himself: setup in each new copy, and tests when the agent is done.
            They run code that the agent may have changed, with your access to this Mac. The agent
            may also run the test command.
          </p>
          <label className="block">
            Time limit in minutes
            <input
              type="number"
              min={1}
              max={1440}
              value={draft.minutes}
              placeholder="The usual limit"
              onChange={(event) => edit({ minutes: event.target.value })}
              className={`${INPUT_CLASS} mt-1`}
            />
          </label>
          <div className="flex items-center gap-2">
            <button type="button" disabled={busy} onClick={() => void save()} className={BUTTON_CLASS}>
              Save project
            </button>
            {canSuggest && (
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  edit({
                    setup: draft.setup || suggested.setup,
                    test: draft.test || suggested.test,
                  })
                }
                className={BUTTON_CLASS}
              >
                Fill in suggestions
              </button>
            )}
          </div>
        </>
      )}
      {message && (
        <p role="status" className={message.ok ? "text-emerald-300" : "text-rose-300"}>
          {message.text}
        </p>
      )}
    </fieldset>
  );
}
