import { useEffect, useState, type KeyboardEvent } from "react";
import type { HistoryActions, SearchMatch, SearchResults, SessionSummary } from "../lib/types";

const SEARCH_DELAY_MS = 150;

export interface ChatsTabProps {
  sessions: SessionSummary[];
  activeSessionId: string | null;
  busy: boolean;
  onRefresh: () => void | Promise<void>;
  onSelect: (sessionId: string) => void | Promise<void>;
  onDelete: (sessionId: string) => void | Promise<void>;
  actions: HistoryActions;
}

function formatSessionTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso.slice(11, 16) || "--:--";
  }
  const now = new Date();
  const isToday =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (isToday) {
    const hh = String(date.getHours()).padStart(2, "0");
    const mm = String(date.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }
  const months = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
  ];
  return `${months[date.getMonth()]} ${date.getDate()}`;
}

/** Text with its matching words highlighted. */
function Snippet({ text }: { text: string }) {
  return (
    <span className="line-clamp-3 break-words text-[11px] text-slate-300">
      {text.split("\u0002").map((part, index) => {
        const [match, rest] = index === 0 ? ["", part] : part.split("\u0003");
        return (
          <span key={index}>
            {match && <mark className="rounded bg-sky-500/30 text-sky-100">{match}</mark>}
            {rest}
          </span>
        );
      })}
    </span>
  );
}

function ResultGroup({
  label,
  matches,
  disabled,
  onChoose,
}: {
  label: string;
  matches: SearchMatch[];
  disabled?: boolean;
  onChoose?: (id: string) => void;
}) {
  if (matches.length === 0) {
    return null;
  }
  return (
    <section aria-label={label} className="mb-3">
      <h4 className="mb-1 text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
        {label}
      </h4>
      <ul className="space-y-2">
        {matches.map((item) => {
          const body = (
            <>
              <span className="flex justify-between gap-2">
                <span className="truncate font-medium text-slate-200">{item.title}</span>
                <span className="shrink-0 font-mono text-[10px] text-slate-400">
                  {formatSessionTime(item.date)}
                </span>
              </span>
              <Snippet text={item.snippet} />
            </>
          );
          const box = "block w-full rounded-lg border border-slate-800/80 bg-slate-900/60 p-2 text-left text-xs";
          return (
            <li key={item.id}>
              {onChoose ? (
                <button
                  type="button"
                  disabled={disabled}
                  onClick={() => onChoose(item.id)}
                  className={`${box} hover:border-slate-700 disabled:cursor-not-allowed disabled:opacity-60`}
                >
                  {body}
                </button>
              ) : (
                <div className={box}>{body}</div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** Saved chats, with search across chats, memories and notes. */
export function ChatsTab({
  sessions,
  activeSessionId,
  busy,
  onRefresh,
  onSelect,
  onDelete,
  actions,
}: ChatsTabProps) {
  const [text, setText] = useState("");
  const [results, setResults] = useState<SearchResults | null>(null);
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const query = text.trim();

  useEffect(() => {
    setError(null);
    if (!query) {
      setResults(null);
      return;
    }
    // An answer that arrives after the text has changed is ignored.
    let current = true;
    const timer = setTimeout(() => {
      actions
        .search(query)
        .then((found) => current && setResults(found))
        .catch((err) => current && setError(err instanceof Error ? err.message : String(err)));
    }, SEARCH_DELAY_MS);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [actions, query]);

  const attempt = (action: Promise<void>) => {
    setError(null);
    action.catch((err) => setError(err instanceof Error ? err.message : String(err)));
  };

  const finishRename = () => {
    const title = renaming?.title.trim();
    const before = sessions.find((session) => session.id === renaming?.id)?.title;
    if (renaming && title && title !== before) {
      attempt(actions.updateChat(renaming.id, { title }));
    }
    setRenaming(null);
  };

  /** Escape clears this field instead of closing the HUD. */
  const onEscape = (event: KeyboardEvent, clear: () => void) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      clear();
    }
  };

  const nothing = results && !results.chats.length && !results.memories.length && !results.notes.length;
  const iconButton =
    "shrink-0 rounded px-1 py-0.5 text-[11px] text-slate-400 transition hover:bg-slate-800 hover:text-slate-100 disabled:cursor-not-allowed disabled:opacity-40";

  return (
    <div role="tabpanel" aria-label="Chats" className="min-h-0 flex-1 overflow-y-auto p-3">
      <input
        type="search"
        value={text}
        placeholder="Search chats, memories and notes"
        aria-label="Search chats, memories and notes"
        onChange={(event) => setText(event.target.value)}
        onKeyDown={(event) => text && onEscape(event, () => setText(""))}
        className="mb-3 w-full rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
      />
      {error && (
        <p role="alert" className="mb-2 text-[11px] text-rose-300">
          {error}
        </p>
      )}

      {query ? (
        <>
          {nothing && <p className="text-xs text-slate-500">Nothing found.</p>}
          {results && (
            <>
              <ResultGroup
                label="Chats"
                matches={results.chats}
                disabled={busy}
                onChoose={(id) => void onSelect(id)}
              />
              <ResultGroup label="Memories" matches={results.memories} />
              <ResultGroup
                label="Notes"
                matches={results.notes}
                onChoose={(name) => attempt(actions.openNote(name))}
              />
            </>
          )}
        </>
      ) : (
        <>
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
              Conversations
            </span>
            <button
              type="button"
              onClick={() => void onRefresh()}
              className="text-[11px] text-slate-400 hover:text-slate-200"
            >
              Refresh
            </button>
          </div>
          {sessions.length === 0 ? (
            <p className="text-xs text-slate-500">No saved chats yet.</p>
          ) : (
            <ul className="space-y-2">
              {sessions.map((session) => {
                const isActive = session.id === activeSessionId;
                const label = session.title?.trim() || "New chat";
                const msgLabel = session.message_count === 1 ? "msg" : "msgs";
                return (
                  <li
                    key={session.id}
                    className={`rounded-lg border p-2 text-xs transition ${
                      isActive
                        ? "border-sky-500/50 bg-sky-500/10"
                        : "border-slate-800/80 bg-slate-900/60 hover:border-slate-700"
                    }`}
                  >
                    {renaming?.id === session.id ? (
                      <input
                        autoFocus
                        value={renaming.title}
                        maxLength={100}
                        aria-label="Chat name"
                        onFocus={(event) => event.target.select()}
                        onChange={(event) =>
                          setRenaming({ id: session.id, title: event.target.value })
                        }
                        onBlur={finishRename}
                        onKeyDown={(event) => {
                          if (event.key === "Enter") {
                            finishRename();
                          }
                          onEscape(event, () => setRenaming(null));
                        }}
                        className="w-full rounded border border-sky-500 bg-slate-950 px-1.5 py-0.5 text-xs text-slate-100 outline-none"
                      />
                    ) : (
                      <button
                        type="button"
                        disabled={busy}
                        aria-current={isActive ? "true" : undefined}
                        onClick={() => void onSelect(session.id)}
                        className="flex w-full min-w-0 items-center gap-1.5 text-left disabled:cursor-not-allowed disabled:opacity-60"
                      >
                        {isActive && (
                          <span
                            aria-hidden="true"
                            className="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-400"
                          />
                        )}
                        <span
                          className={`truncate font-medium ${isActive ? "text-sky-100" : "text-slate-200"}`}
                        >
                          {label}
                        </span>
                      </button>
                    )}
                    <div className="mt-0.5 flex items-center justify-between gap-1">
                      <span className="truncate font-mono text-[10px] text-slate-400">
                        {session.message_count} {msgLabel} · {formatSessionTime(session.updated_at)}
                      </span>
                      <span className="flex shrink-0">
                        <button
                          type="button"
                          aria-label={`Pin chat: ${label}`}
                          aria-pressed={Boolean(session.pinned)}
                          title={session.pinned ? "Unpin" : "Pin to the top"}
                          onClick={() =>
                            attempt(actions.updateChat(session.id, { pinned: !session.pinned }))
                          }
                          className={`${iconButton} ${session.pinned ? "!text-sky-300" : ""}`}
                        >
                          {session.pinned ? "★" : "☆"}
                        </button>
                        <button
                          type="button"
                          aria-label={`Rename chat: ${label}`}
                          title="Rename"
                          onClick={() => setRenaming({ id: session.id, title: label })}
                          className={iconButton}
                        >
                          ✎
                        </button>
                        <button
                          type="button"
                          aria-label={`Delete chat: ${label}`}
                          title="Delete"
                          disabled={busy && isActive}
                          onClick={() => void onDelete(session.id)}
                          className={`${iconButton} hover:bg-rose-500/20 hover:text-rose-300`}
                        >
                          ✕
                        </button>
                      </span>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
