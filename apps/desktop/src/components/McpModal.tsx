import { useState, type FormEvent } from "react";
import type {
  MCPSafetyMode,
  MCPServerPatch,
  MCPServerStatus,
  MCPServerUpsertPayload,
} from "../lib/types";

export interface McpModalProps {
  connected: boolean;
  servers: MCPServerStatus[];
  onClose: () => void;
  onRefresh: () => void | Promise<void>;
  onAdd: (payload: MCPServerUpsertPayload) => Promise<void>;
  onReload: (name: string) => Promise<void>;
  onUpdate: (
    name: string,
    patch: MCPServerPatch,
  ) => Promise<void>;
  onDelete: (name: string) => Promise<void>;
}

type AddMode = "json" | "manual";

function splitShellArgs(input: string): string[] {
  const args: string[] = [];
  let current = "";
  let quote: "'" | '"' | null = null;
  let escaping = false;

  for (let i = 0; i < input.length; i += 1) {
    const ch = input[i];
    if (escaping) {
      current += ch;
      escaping = false;
      continue;
    }
    if (ch === "\\" && quote !== "'") {
      escaping = true;
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current.length > 0) {
        args.push(current);
        current = "";
      }
      continue;
    }
    current += ch;
  }

  if (current.length > 0) {
    args.push(current);
  }
  return args;
}

function parseEnvLines(input: string): Record<string, string> {
  const env: Record<string, string> = {};
  for (const rawLine of input.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      continue;
    }
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) {
      throw new Error(`Invalid env line "${line}" (expected KEY=VALUE).`);
    }
    const key = line.slice(0, eqIdx).trim();
    const value = line.slice(eqIdx + 1);
    if (!key) {
      throw new Error(`Invalid env line "${line}" (empty key).`);
    }
    env[key] = value;
  }
  return env;
}

function extractErrorMessage(err: unknown): string {
  if (err instanceof Error) {
    return err.message;
  }
  return String(err);
}

/** Modal dialog for viewing, adding, configuring, reloading, and removing stdio MCP servers. */
export function McpModal({
  connected,
  servers,
  onClose,
  onRefresh,
  onAdd,
  onReload,
  onUpdate,
  onDelete,
}: McpModalProps) {
  const [addMode, setAddMode] = useState<AddMode>("json");
  const [jsonDraft, setJsonDraft] = useState("");
  const [manualName, setManualName] = useState("");
  const [manualCommand, setManualCommand] = useState("");
  const [manualArgs, setManualArgs] = useState("");
  const [manualEnv, setManualEnv] = useState("");
  const [safety, setSafety] = useState<MCPSafetyMode>("smart");
  const [submitting, setSubmitting] = useState(false);
  const [busyServer, setBusyServer] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [expandedTools, setExpandedTools] = useState<Record<string, boolean>>({});

  const toggleExpanded = (name: string) => {
    setExpandedTools((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  const handleAddSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      if (addMode === "json") {
        const trimmed = jsonDraft.trim();
        if (!trimmed) {
          throw new Error("Paste an mcpServers JSON snippet to add a server.");
        }
        await onAdd({ raw_json: trimmed, safety });
        setJsonDraft("");
      } else {
        const name = manualName.trim();
        const command = manualCommand.trim();
        if (!name || !command) {
          throw new Error("Both server name and command path are required.");
        }
        const args = splitShellArgs(manualArgs);
        const env = parseEnvLines(manualEnv);
        await onAdd({
          name,
          command,
          args,
          env,
          enabled: true,
          safety,
        });
        setManualName("");
        setManualCommand("");
        setManualArgs("");
        setManualEnv("");
      }
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const runServerAction = async (name: string, fn: () => Promise<void>) => {
    setError(null);
    setBusyServer(name);
    try {
      await fn();
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusyServer(null);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/75 p-4 backdrop-blur-sm"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="MCP Integrations"
        className="flex max-h-[85vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-700/80 bg-slate-900/95 shadow-2xl"
      >
        <div className="flex shrink-0 items-center justify-between border-b border-slate-800 px-5 py-3.5">
          <div>
            <h2 className="text-sm font-semibold text-slate-100">
              MCP Integrations
            </h2>
            <p className="mt-0.5 text-[11px] text-slate-400">
              Stored locally in ~/.alfred/mcp.json (0600). Secrets are redacted from logs and UI.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={!connected}
              onClick={() => void onRefresh()}
              className="rounded-lg border border-slate-700/80 bg-slate-800/80 px-2.5 py-1 text-[11px] font-medium text-slate-200 transition hover:bg-slate-700 disabled:opacity-50"
            >
              Refresh
            </button>
            <button
              type="button"
              aria-label="Close MCP Integrations"
              onClick={onClose}
              className="rounded-lg px-2 py-1 text-xs text-slate-400 transition hover:bg-slate-800 hover:text-white"
            >
              ✕
            </button>
          </div>
        </div>

        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-4">
          {error && (
            <div
              role="alert"
              className="rounded-lg border border-rose-500/40 bg-rose-950/60 px-3 py-2 text-xs text-rose-200"
            >
              {error}
            </div>
          )}

          {/* Configured Servers */}
          <section aria-label="Configured MCP servers">
            <h3 className="mb-2 text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
              Configured Servers ({servers.length})
            </h3>
            {servers.length === 0 ? (
              <p className="rounded-xl border border-dashed border-slate-800 bg-slate-950/40 px-4 py-5 text-center text-xs text-slate-500">
                No MCP servers configured yet. Paste a JSON snippet or add one manually below.
              </p>
            ) : (
              <ul className="space-y-2.5">
                {servers.map((srv) => {
                  const isBusy = busyServer === srv.name;
                  const safeCount = srv.tools.filter((t) => t.safety_tier === "safe").length;
                  const confirmCount = srv.tools.filter((t) => t.safety_tier !== "safe").length;
                  const isExpanded = Boolean(expandedTools[srv.name]);
                  const cmdLine = [srv.command, ...srv.args_redacted].join(" ");

                  return (
                    <li
                      key={srv.name}
                      className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-2">
                          <span
                            aria-hidden="true"
                            className={`h-2 w-2 shrink-0 rounded-full ${
                              !srv.enabled
                                ? "bg-slate-500"
                                : srv.connected
                                  ? "bg-emerald-400"
                                  : "bg-rose-400"
                            }`}
                          />
                          <span className="font-mono text-xs font-semibold text-slate-100">
                            {srv.name}
                          </span>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                              !srv.enabled
                                ? "bg-slate-800 text-slate-400"
                                : srv.connected
                                  ? "bg-emerald-500/15 text-emerald-300"
                                  : "bg-rose-500/15 text-rose-300"
                            }`}
                          >
                            {!srv.enabled
                              ? "Disabled"
                              : srv.connected
                                ? `Connected · ${srv.tools.length} ${
                                    srv.tools.length === 1 ? "tool" : "tools"
                                  }`
                                : "Error"}
                          </span>
                        </div>

                        <div className="flex items-center gap-1.5">
                          <select
                            aria-label={`Safety mode for ${srv.name}`}
                            value={srv.safety}
                            disabled={isBusy || !connected}
                            onChange={(e) =>
                              void runServerAction(srv.name, () =>
                                onUpdate(srv.name, {
                                  safety: e.target.value as MCPSafetyMode,
                                }),
                              )
                            }
                            className="rounded border border-slate-700 bg-slate-900 px-1.5 py-1 text-[11px] text-slate-200 outline-none focus:border-sky-500 disabled:opacity-50"
                          >
                            <option value="smart">Smart</option>
                            <option value="confirm">Confirm</option>
                            <option value="safe">Trusted</option>
                          </select>

                          <button
                            type="button"
                            disabled={isBusy || !connected || !srv.enabled}
                            onClick={() =>
                              void runServerAction(srv.name, () =>
                                onReload(srv.name),
                              )
                            }
                            className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-[11px] text-slate-200 transition hover:bg-slate-800 disabled:opacity-40"
                          >
                            Reload
                          </button>

                          <button
                            type="button"
                            disabled={isBusy || !connected}
                            onClick={() =>
                              void runServerAction(srv.name, () =>
                                onUpdate(srv.name, { enabled: !srv.enabled }),
                              )
                            }
                            className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-[11px] text-slate-200 transition hover:bg-slate-800 disabled:opacity-40"
                          >
                            {srv.enabled ? "Disable" : "Enable"}
                          </button>

                          <button
                            type="button"
                            aria-label={`Remove server ${srv.name}`}
                            disabled={isBusy || !connected}
                            onClick={() =>
                              void runServerAction(srv.name, () =>
                                onDelete(srv.name),
                              )
                            }
                            className="rounded border border-slate-800 px-1.5 py-1 text-[11px] text-slate-400 transition hover:border-rose-500/40 hover:bg-rose-500/20 hover:text-rose-300 disabled:opacity-40"
                          >
                            ✕
                          </button>
                        </div>
                      </div>

                      <p className="mt-1.5 truncate font-mono text-[10px] text-slate-400" title={cmdLine}>
                        {cmdLine}
                      </p>
                      {srv.env_keys.length > 0 && (
                        <p className="mt-0.5 text-[10px] text-slate-500">
                          Env keys: {srv.env_keys.join(", ")}
                        </p>
                      )}
                      <label
                        title="For servers that search or read public websites. Alfred asks before using them in a chat that has read private data, and treats their results as untrusted."
                        className="mt-1.5 flex w-fit items-center gap-1.5 text-[11px] text-slate-300"
                      >
                        <input
                          type="checkbox"
                          aria-label={`Public web for ${srv.name}`}
                          checked={srv.public_web}
                          disabled={isBusy || !connected}
                          onChange={(e) => {
                            const publicWeb = e.target.checked;
                            void runServerAction(srv.name, () =>
                              onUpdate(srv.name, { public_web: publicWeb }),
                            );
                          }}
                        />
                        Uses the public web
                      </label>
                      {srv.error && (
                        <p className="mt-1 rounded bg-rose-950/50 px-2 py-1 text-[11px] text-rose-300">
                          {srv.error}
                        </p>
                      )}

                      {srv.tools.length > 0 && (
                        <div className="mt-2">
                          <button
                            type="button"
                            aria-expanded={isExpanded}
                            onClick={() => toggleExpanded(srv.name)}
                            className="text-[11px] font-medium text-sky-400 hover:text-sky-300"
                          >
                            {isExpanded ? "▾" : "▸"} View tools ({safeCount} safe, {confirmCount} confirm)
                          </button>
                          {isExpanded && (
                            <ul className="mt-1.5 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-slate-800/80 bg-slate-900/70 p-2">
                              {srv.tools.map((tool) => (
                                <li
                                  key={tool.registered_name}
                                  className="flex items-start justify-between gap-2 text-[11px]"
                                >
                                  <div className="min-w-0">
                                    <span className="font-mono text-slate-200">
                                      {tool.name}
                                    </span>
                                    {tool.description && (
                                      <p className="truncate text-[10px] text-slate-400">
                                        {tool.description}
                                      </p>
                                    )}
                                  </div>
                                  <span
                                    className={`shrink-0 rounded px-1.5 py-0.5 font-mono text-[9px] font-semibold uppercase ${
                                      tool.safety_tier === "safe"
                                        ? "bg-emerald-500/15 text-emerald-300"
                                        : tool.destructive
                                          ? "bg-rose-500/20 text-rose-300"
                                          : "bg-amber-500/15 text-amber-300"
                                    }`}
                                  >
                                    {tool.destructive ? "DESTRUCTIVE" : tool.safety_tier}
                                  </span>
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          {/* Add Server */}
          <section
            aria-label="Add MCP server"
            className="rounded-xl border border-slate-800 bg-slate-950/50 p-3.5"
          >
            <div className="mb-3 flex items-center justify-between gap-2">
              <h3 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-400">
                Add Server
              </h3>
              <div className="flex rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-[11px]">
                <button
                  type="button"
                  onClick={() => {
                    setAddMode("json");
                    setError(null);
                  }}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    addMode === "json"
                      ? "bg-slate-700 text-white"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  Paste JSON
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setAddMode("manual");
                    setError(null);
                  }}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    addMode === "manual"
                      ? "bg-slate-700 text-white"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  Manual
                </button>
              </div>
            </div>

            <form onSubmit={(e) => void handleAddSubmit(e)} className="space-y-3">
              {addMode === "json" ? (
                <textarea
                  aria-label="MCP JSON snippet"
                  rows={5}
                  value={jsonDraft}
                  onChange={(e) => setJsonDraft(e.target.value)}
                  placeholder={`{\n  "mcpServers": {\n    "my-server": {\n      "command": "/path/to/binary",\n      "args": ["mcp", "--key", "..."]\n    }\n  }\n}`}
                  className="w-full rounded-lg border border-slate-800 bg-slate-900/90 px-3 py-2 font-mono text-[11px] text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
                />
              ) : (
                <div className="space-y-2.5">
                  <div className="grid grid-cols-2 gap-2.5">
                    <label className="block text-[11px] text-slate-300">
                      <span>Name</span>
                      <input
                        type="text"
                        value={manualName}
                        onChange={(e) => setManualName(e.target.value)}
                        placeholder="linear"
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 font-mono text-xs text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
                      />
                    </label>
                    <label className="block text-[11px] text-slate-300">
                      <span>Command</span>
                      <input
                        type="text"
                        value={manualCommand}
                        onChange={(e) => setManualCommand(e.target.value)}
                        placeholder="/usr/local/bin/my-mcp"
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 font-mono text-xs text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
                      />
                    </label>
                  </div>
                  <label className="block text-[11px] text-slate-300">
                    <span>Arguments</span>
                    <input
                      type="text"
                      value={manualArgs}
                      onChange={(e) => setManualArgs(e.target.value)}
                      placeholder='mcp --key "your_key"'
                      className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 font-mono text-xs text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
                    />
                  </label>
                  <label className="block text-[11px] text-slate-300">
                    <span>Environment (optional, KEY=VALUE per line)</span>
                    <textarea
                      rows={2}
                      value={manualEnv}
                      onChange={(e) => setManualEnv(e.target.value)}
                      placeholder="API_KEY=..."
                      className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 font-mono text-[11px] text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
                    />
                  </label>
                </div>
              )}

              <div className="flex items-center justify-between gap-3">
                <label className="flex items-center gap-2 text-xs text-slate-400">
                  <span>Safety:</span>
                  <select
                    aria-label="New server safety mode"
                    value={safety}
                    onChange={(e) => setSafety(e.target.value as MCPSafetyMode)}
                    className="rounded-lg border border-slate-700 bg-slate-900 px-2 py-1 text-xs text-slate-100 outline-none focus:border-sky-500"
                  >
                    <option value="smart">Smart (Recommended)</option>
                    <option value="confirm">Confirm all</option>
                    <option value="safe">Trusted (asks only to delete)</option>
                  </select>
                </label>

                <button
                  type="submit"
                  disabled={!connected || submitting}
                  className="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500 disabled:cursor-not-allowed disabled:bg-slate-800 disabled:text-slate-500"
                >
                  {submitting ? "Connecting…" : "+ Add Server"}
                </button>
              </div>
            </form>
          </section>
        </div>
      </div>
    </div>
  );
}
