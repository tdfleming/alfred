import { useEffect, useRef, useState, type FormEvent } from "react";
import emblemUrl from "../assets/alfred-emblem.webp";
import type { AlfredState, ChatMessage, ConfirmRequest, PageSource, SidecarStatus, SkillInfo, ToolCallEvent, WebsiteStatus } from "../lib/types";
import type { ResolveConfirm } from "../lib/confirm";
import { ConfirmCard } from "./ConfirmCard";
import { MarkdownContent } from "./MarkdownContent";
import { OrbCanvas } from "./OrbCanvas";
import { WebsiteBar } from "./WebsiteBar";

export interface ChatPanelProps {
  connected: boolean;
  state: AlfredState;
  audioLevel: number;
  transcript: string;
  messages: ChatMessage[];
  pendingConfirm: ConfirmRequest | null;
  sending: boolean;
  sidecarError: string | null;
  sidecarPhase: SidecarStatus["phase"];
  skills: SkillInfo[];
  onRestartSidecar: () => void | Promise<void>;
  lastError: string | null;
  onSendMessage: (text: string) => void | Promise<void>;
  onOpenFile: (path: string) => void;
  onResolveConfirm: ResolveConfirm;
  onClearError: () => void;
  website: WebsiteStatus | null;
  onChangeWebsite: (action: "show" | "close") => void | Promise<void>;
}

const STATE_SUBTITLES: Record<AlfredState, string> = {
  idle: "Ready, sir.",
  listening: "Listening, sir...",
  thinking: "Thinking...",
  speaking: "Speaking...",
  awaiting_confirmation: "Awaiting confirmation...",
  stopped: "Emergency stop active.",
  offline: "Sidecar offline.",
};

/** Name a tool call, showing which skill was used rather than that one was. */
function toolLabel({ name, arguments_json }: ToolCallEvent): string {
  if (name === "use_skill") {
    try {
      return `✦ ${String(JSON.parse(arguments_json).name)}`;
    } catch {
      // Fall through to the plain name.
    }
  }
  return `⚙ ${name}`;
}

/** Pages and files Alfred used for a reply. The list comes from his tools, never from the model's text. */
function Sources({
  pages,
  onOpenFile,
}: {
  pages: PageSource[];
  onOpenFile: (path: string) => void;
}) {
  return (
    <div className="mt-2 border-t border-slate-700/80 pt-1.5 text-[11px]">
      <h4 className="font-semibold text-slate-400">Sources</h4>
      <ul aria-label="Sources">
        {pages.map(({ title, url, path }) =>
          path !== undefined ? (
            <li key={`${path} ${title}`} className="truncate">
              <button
                type="button"
                title={path}
                onClick={() => onOpenFile(path)}
                className="text-sky-300 hover:underline"
              >
                {title}
              </button>{" "}
              <span className="text-slate-500">{path.split("/").at(-2)}</span>
            </li>
          ) : (
            <li key={url} className="truncate">
              <a
                href={url}
                title={url}
                target="_blank"
                rel="noreferrer noopener"
                className="text-sky-300 hover:underline"
              >
                {title}
              </a>{" "}
              {title !== url && <span className="text-slate-500">{new URL(url).hostname}</span>}
            </li>
          ),
        )}
      </ul>
    </div>
  );
}

/** Center HUD panel containing the Orb centerpiece, streaming transcript/chat, inline confirm, and input. */
export function ChatPanel({
  connected,
  state,
  audioLevel,
  transcript,
  messages,
  pendingConfirm,
  sending,
  sidecarError,
  sidecarPhase,
  skills,
  onRestartSidecar,
  lastError,
  onSendMessage,
  onOpenFile,
  onResolveConfirm,
  onClearError,
  website,
  onChangeWebsite,
}: ChatPanelProps) {
  const [draft, setDraft] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);
  const endOfMessagesRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    endOfMessagesRef.current?.scrollIntoView?.({ behavior: "smooth" });
  }, [messages, pendingConfirm]);

  // While only "/" and part of a name is typed, offer the skills that match.
  const typedSkill = /^\/([a-z0-9-]*)$/.exec(draft)?.[1];
  const suggestions =
    typedSkill === undefined
      ? []
      : skills.filter((skill) => skill.on && !skill.hidden && skill.name.startsWith(typedSkill));
  const chooseSkill = (name: string) => {
    setDraft(`/${name} `);
    inputRef.current?.focus();
  };

  const handleSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (suggestions.length > 0) {
      chooseSkill(suggestions[0].name);
      return;
    }
    const trimmed = draft.trim();
    if (!trimmed || !connected || sending) {
      return;
    }
    setDraft("");
    void onSendMessage(trimmed);
  };

  const subtitle =
    state === "listening" && transcript.trim()
      ? `"${transcript.trim()}"`
      : STATE_SUBTITLES[state] ?? "Ready, sir.";

  const activeError = sidecarError || lastError;

  return (
    <main className="flex min-w-0 flex-1 flex-col bg-slate-950/35">
      {/* Compact Orb Centerpiece */}
      <div className="flex shrink-0 flex-col items-center justify-center border-b border-slate-800/80 py-3">
        <OrbCanvas state={state} audioLevel={audioLevel} size={76} />
        <p className="mt-1 max-w-md truncate px-4 text-xs font-medium text-slate-300">
          {subtitle}
        </p>
      </div>

      {sidecarPhase === "restarting" && (
        <p
          role="status"
          className="mx-4 mt-2.5 rounded-lg border border-sky-500/40 bg-sky-950/40 px-3 py-1.5 text-xs text-sky-200"
        >
          Restarting Alfred&apos;s backend…
        </p>
      )}

      {/* Error banner */}
      {activeError && (
        <div
          role="alert"
          className="mx-4 mt-2.5 flex items-center justify-between gap-2 rounded-lg border border-rose-500/40 bg-rose-950/50 px-3 py-1.5 text-xs text-rose-200"
        >
          <span className="truncate" title={activeError}>
            {activeError}
          </span>
          {sidecarPhase === "failed" && (
            <button
              type="button"
              onClick={() => void onRestartSidecar()}
              className="shrink-0 rounded-md border border-rose-400/50 px-2 py-0.5 text-[11px] font-medium text-rose-100 hover:bg-rose-900"
            >
              Restart
            </button>
          )}
          {lastError && (
            <button
              type="button"
              onClick={onClearError}
              className="shrink-0 text-[11px] font-medium text-rose-300 hover:text-white"
            >
              Dismiss
            </button>
          )}
        </div>
      )}

      {/* Streamed Messages */}
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3">
        {messages.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-3 text-center text-xs text-slate-500">
            <img src={emblemUrl} alt="" className="h-44 w-44" />
            Ask Alfred anything, or press Opt+Space to speak.
          </div>
        ) : (
          messages.map((msg) => (
            <div
              key={msg.id}
              className={`flex flex-col ${
                msg.role === "user" ? "items-end" : "items-start"
              }`}
            >
              <div
                className={`max-w-[85%] rounded-2xl border px-3.5 py-2 text-xs leading-relaxed ${
                  msg.role === "user"
                    ? "border-sky-500/30 bg-sky-500/15 text-sky-50"
                    : "border-slate-800 bg-slate-900/80 text-slate-100"
                }`}
              >
                <div className="mb-0.5 flex items-center gap-2 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                  <span>{msg.role === "user" ? "You" : "Alfred"}</span>
                  {msg.streaming && (
                    <span className="text-sky-400">streaming…</span>
                  )}
                  {msg.cancelled && (
                    <span className="text-rose-400">cancelled</span>
                  )}
                </div>

                {msg.toolCalls && msg.toolCalls.length > 0 && (
                  <div className="mb-1.5 flex flex-wrap gap-1">
                    {msg.toolCalls.map((tc) => (
                      <span
                        key={tc.id}
                        className="rounded border border-slate-700 bg-slate-800/90 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
                      >
                        {toolLabel(tc)}
                      </span>
                    ))}
                  </div>
                )}

                {msg.role === "assistant" ? (
                  <div className="break-words">
                    <MarkdownContent content={msg.content} />
                  </div>
                ) : (
                  <p className="whitespace-pre-wrap break-words">{msg.content}</p>
                )}

                {msg.sources && msg.sources.length > 0 && (
                  <Sources pages={msg.sources} onOpenFile={onOpenFile} />
                )}
              </div>
            </div>
          ))
        )}
        <div ref={endOfMessagesRef} />
      </div>

      <WebsiteBar website={website} onChange={onChangeWebsite} />

      {/* Inline Confirmation Card */}
      {pendingConfirm && (
        <div className="shrink-0 px-4 pb-2.5">
          <ConfirmCard
            key={pendingConfirm.request_id}
            request={pendingConfirm}
            onResolve={onResolveConfirm}
          />
        </div>
      )}

      {suggestions.length > 0 && (
        <ul
          aria-label="Skills"
          className="max-h-40 shrink-0 overflow-y-auto border-t border-slate-800/80 bg-slate-950/80 p-2"
        >
          {suggestions.map((skill) => (
            <li key={skill.id}>
              <button
                type="button"
                onClick={() => chooseSkill(skill.name)}
                className="block w-full truncate rounded px-2 py-1 text-left text-xs text-slate-300 hover:bg-slate-800"
              >
                <span className="font-mono text-sky-300">/{skill.name}</span> {skill.description}
              </button>
            </li>
          ))}
        </ul>
      )}

      {/* Typed Chat Input */}
      <form
        onSubmit={handleSubmit}
        className="flex shrink-0 items-center gap-2 border-t border-slate-800/80 bg-slate-950/60 p-3"
      >
        <input
          ref={inputRef}
          type="text"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (suggestions.length > 0 && e.key === "Tab") {
              e.preventDefault();
              chooseSkill(suggestions[0].name);
            } else if (suggestions.length > 0 && e.key === "Escape") {
              // Close the list instead of the HUD.
              e.stopPropagation();
              setDraft("");
            }
          }}
          placeholder="Type a message..."
          disabled={!connected}
          aria-label="Message Alfred"
          className="min-w-0 flex-1 rounded-xl border border-slate-800 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 placeholder-slate-500 outline-none transition focus:border-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
        />
        <button
          type="submit"
          disabled={!connected || sending || draft.trim().length === 0}
          className="rounded-xl bg-sky-600 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-sky-500 disabled:cursor-not-allowed disabled:bg-slate-800 disabled:text-slate-500"
        >
          {sending ? "Sending" : "Send"}
        </button>
      </form>
    </main>
  );
}
