import { useCallback, useEffect, useState } from "react";
import type { FolderActions, SearchFolder } from "../lib/types";
import { BUTTON_CLASS } from "./settingsStyles";

/** Settings section for choosing which folders Alfred may search. Changes apply at once. */
export function FoldersSection({
  actions,
  modelHost,
}: {
  actions: FolderActions;
  /** Where the model runs, or null if it is on this Mac. */
  modelHost: string | null;
}) {
  const [folders, setFolders] = useState<SearchFolder[] | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const run = useCallback(async (action: () => Promise<SearchFolder[]>) => {
    setBusy(true);
    setFailure(null);
    try {
      setFolders(await action());
    } catch (err) {
      setFailure(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    void run(actions.list);
  }, [actions, run]);

  return (
    <div className="space-y-4 text-xs leading-relaxed text-slate-300">
      <p>
        Alfred can search the documents in folders you add here, and say which file and page an
        answer came from. He searches with Spotlight and keeps no copy of your files.
      </p>
      {modelHost !== null && (
        <p className="text-amber-200">
          The passages he finds are sent to your model server at{" "}
          <code className="text-sky-300">{modelHost}</code>, which is not on this Mac.
        </p>
      )}
      {failure && (
        <p role="alert" className="text-rose-300">
          {failure}
        </p>
      )}
      {folders?.length === 0 && (
        <p className="text-slate-400">No folders yet, so Alfred does not search your files.</p>
      )}
      {folders !== null && folders.length > 0 && (
        <ul aria-label="Folders" className="space-y-2">
          {folders.map(({ path, problem }) => (
            <li
              key={path}
              className="flex items-start justify-between gap-3 rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2"
            >
              <div className="min-w-0">
                <p className="font-semibold text-slate-100">{path.split("/").pop()}</p>
                <p className="break-all text-[11px] text-slate-400">{path}</p>
                {problem && <p className="text-[11px] text-amber-300">{problem}</p>}
              </div>
              <button
                type="button"
                aria-label={`Remove ${path}`}
                disabled={busy}
                onClick={() => void run(() => actions.remove(path))}
                className={BUTTON_CLASS}
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
      <button
        type="button"
        disabled={busy}
        onClick={() => void run(actions.add)}
        className={BUTTON_CLASS}
      >
        Add folder…
      </button>
      <p className="text-slate-400">Removing a folder here does not delete anything in it.</p>
    </div>
  );
}
