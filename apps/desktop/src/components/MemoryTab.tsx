import { useState } from "react";
import { formatSessionTime } from "../lib/time";
import type { MemoryFact, MemoryPatch } from "../lib/types";

export interface MemoryTabProps {
  memories: MemoryFact[];
  /** True while Alfred is replying, when another chat can't be opened. */
  busy: boolean;
  onRefresh: () => void | Promise<void>;
  onDelete: (factId: number) => void | Promise<void>;
  onOpenChat: (sessionId: string) => void | Promise<void>;
  onUpdate: (factId: number, patch: MemoryPatch) => Promise<void>;
}

const ICON_BUTTON =
  "shrink-0 rounded px-1 py-0.5 text-[11px] transition hover:bg-slate-800 hover:text-slate-100";

/** Saved memories: where each came from, whether Alfred always sees it, and editing. */
export function MemoryTab({
  memories,
  busy,
  onRefresh,
  onDelete,
  onOpenChat,
  onUpdate,
}: MemoryTabProps) {
  const [editing, setEditing] = useState<{ id: number; text: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const update = async (factId: number, patch: MemoryPatch) => {
    setError(null);
    try {
      await onUpdate(factId, patch);
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    }
  };

  const saveEdit = async (fact: MemoryFact) => {
    const content = editing?.text.trim();
    if (!content || content === fact.content || (await update(fact.id, { content }))) {
      setEditing(null);
    }
  };

  return (
    <div role="tabpanel" aria-label="Memory" className="min-h-0 flex-1 overflow-y-auto p-3">
      <div className="mb-2 flex items-center justify-between">
        <span className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
          Saved Facts
        </span>
        <button
          type="button"
          onClick={() => void onRefresh()}
          className="text-[11px] text-slate-400 hover:text-slate-200"
        >
          Refresh
        </button>
      </div>
      {error && (
        <p role="alert" className="mb-2 text-[11px] text-rose-300">
          {error}
        </p>
      )}
      {memories.length === 0 ? (
        <p className="text-xs text-slate-500">No saved facts yet.</p>
      ) : (
        <ul className="space-y-2">
          {memories.map((fact) => (
            <li
              key={fact.id}
              className="rounded-lg border border-slate-800/80 bg-slate-900/60 p-2 text-xs"
            >
              {editing?.id === fact.id ? (
                <div>
                  <textarea
                    autoFocus
                    rows={3}
                    maxLength={1000}
                    value={editing.text}
                    aria-label="Memory text"
                    onChange={(event) => setEditing({ id: fact.id, text: event.target.value })}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && !event.shiftKey) {
                        event.preventDefault();
                        void saveEdit(fact);
                      } else if (event.key === "Escape") {
                        // Cancel the edit instead of closing the HUD.
                        event.stopPropagation();
                        setEditing(null);
                      }
                    }}
                    className="w-full rounded border border-sky-500 bg-slate-950 px-1.5 py-1 text-xs text-slate-100 outline-none"
                  />
                  <div className="flex justify-end gap-2 text-[11px]">
                    <button
                      type="button"
                      onClick={() => setEditing(null)}
                      className="text-slate-400 hover:text-slate-200"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      disabled={!editing.text.trim()}
                      onClick={() => void saveEdit(fact)}
                      className="text-sky-300 hover:text-sky-200 disabled:opacity-40"
                    >
                      Save
                    </button>
                  </div>
                </div>
              ) : (
                <p className="break-words text-slate-200">{fact.content}</p>
              )}
              {(fact.private || fact.loaded === false) && (
                <p className="mt-1 text-[10px] text-amber-300">
                  {fact.private ? "Private: found only by searching" : "Looked up when needed"}
                </p>
              )}
              <div className="mt-1 flex items-center justify-between gap-1">
                <span className="min-w-0 truncate text-[10px] text-slate-400">
                  {fact.session_id && fact.session_title ? (
                    <button
                      type="button"
                      disabled={busy}
                      title={`Open the chat \u201c${fact.session_title}\u201d`}
                      onClick={() => void onOpenChat(fact.session_id!)}
                      className="max-w-full truncate hover:text-sky-300 disabled:cursor-not-allowed"
                    >
                      {formatSessionTime(fact.created_at)} · {fact.session_title}
                    </button>
                  ) : (
                    formatSessionTime(fact.created_at)
                  )}
                </span>
                <span className="flex shrink-0">
                  <button
                    type="button"
                    aria-label={`Private: ${fact.content}`}
                    aria-pressed={Boolean(fact.private)}
                    title={
                      fact.private
                        ? "Private. Choose to always show it to Alfred."
                        : "Make private, so Alfred finds it only by searching"
                    }
                    onClick={() => void update(fact.id, { private: !fact.private })}
                    className={`${ICON_BUTTON} ${fact.private ? "" : "opacity-40 grayscale"}`}
                  >
                    {fact.private ? "🔒" : "🔓"}
                  </button>
                  {!fact.private && (
                    <button
                      type="button"
                      aria-label={`Pin fact: ${fact.content}`}
                      aria-pressed={Boolean(fact.pinned)}
                      title={fact.pinned ? "Unpin" : "Pin, so Alfred always sees it"}
                      onClick={() => void update(fact.id, { pinned: !fact.pinned })}
                      className={`${ICON_BUTTON} ${fact.pinned ? "text-sky-300" : "text-slate-400"}`}
                    >
                      {fact.pinned ? "★" : "☆"}
                    </button>
                  )}
                  <button
                    type="button"
                    aria-label={`Edit fact: ${fact.content}`}
                    title="Edit"
                    onClick={() => setEditing({ id: fact.id, text: fact.content })}
                    className={`${ICON_BUTTON} text-slate-400`}
                  >
                    ✎
                  </button>
                  <button
                    type="button"
                    aria-label={`Delete fact: ${fact.content}`}
                    title="Delete"
                    onClick={() => void onDelete(fact.id)}
                    className={`${ICON_BUTTON} text-slate-400 hover:bg-rose-500/20 hover:text-rose-300`}
                  >
                    ✕
                  </button>
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
