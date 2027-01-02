import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WsEvent } from "../lib/types";
import { useAlfred } from "./useAlfred";

const invokeMock = vi.fn();
const listenMock = vi.fn();

vi.mock("@tauri-apps/api/core", () => ({
  invoke: (...args: unknown[]) => invokeMock(...args),
}));

vi.mock("@tauri-apps/api/event", () => ({
  listen: (...args: unknown[]) => listenMock(...args),
}));

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  static OPEN = 1;
  static CLOSED = 3;

  readonly url: string;
  readyState = MockWebSocket.OPEN;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  close = vi.fn(() => {
    this.readyState = MockWebSocket.CLOSED;
  });

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  emitOpen(): void {
    this.onopen?.(new Event("open"));
  }

  emitMessage(data: WsEvent): void {
    this.onmessage?.({ data: JSON.stringify(data) } as MessageEvent);
  }
}

describe("useAlfred session management", () => {
  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket as unknown as typeof WebSocket);
    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ =
      {};
    invokeMock.mockReset();
    invokeMock.mockImplementation((cmd: string) => {
      if (cmd === "get_sidecar_connection") {
        return Promise.resolve({
          base_url: "http://127.0.0.1:43210",
          ws_url: "ws://127.0.0.1:43210/ws",
          token: "tok-123",
        });
      }
      return Promise.resolve(undefined);
    });
    listenMock.mockReset();
    listenMock.mockResolvedValue(() => {});
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> })
      .__TAURI_INTERNALS__;
  });

  it("hydrates latest session messages, switches sessions, resets for new chat, and deletes active session", async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const path = new URL(url).pathname;
      const method = init?.method ?? "GET";

      if (path === "/api/status") {
        return {
          ok: true,
          json: async () => ({
            llm: {
              online: true,
              model: "Qwen4-35B-A3B",
              vision: true,
              reasoning_efforts: ["low", "high"],
              error: null,
            },
            permissions: {
              microphone: true,
              accessibility: true,
              screen_recording: true,
              all_granted: true,
              instructions: [],
            },
            effort_mode: "auto",
            voice_state: "idle",
            voice_enabled: false,
            aec_active: false,
          }),
        };
      }
      if (path === "/api/sessions" && method === "GET") {
        return {
          ok: true,
          json: async () => ({
            active_session_id: "sess-latest",
            sessions: [
              {
                id: "sess-latest",
                title: "Latest chat",
                created_at: "2026-12-30T18:00:00Z",
                updated_at: "2026-12-30T18:05:00Z",
                message_count: 2,
              },
              {
                id: "sess-older",
                title: "Older chat",
                created_at: "2026-12-29T10:00:00Z",
                updated_at: "2026-12-29T10:05:00Z",
                message_count: 1,
              },
            ],
          }),
        };
      }
      if (path === "/api/sessions/sess-latest/messages" && method === "GET") {
        return {
          ok: true,
          json: async () => ({
            session_id: "sess-latest",
            messages: [
              {
                id: "1",
                role: "user",
                content: "Hello again",
                created_at: "2026-12-30T18:00:00Z",
              },
              {
                id: "2",
                role: "assistant",
                content: "Welcome back, sir.",
                created_at: "2026-12-30T18:00:05Z",
              },
            ],
          }),
        };
      }
      if (path === "/api/sessions/sess-older/select" && method === "POST") {
        return {
          ok: true,
          json: async () => ({
            session_id: "sess-older",
            messages: [
              {
                id: "10",
                role: "user",
                content: "Old question",
                created_at: "2026-12-29T10:00:00Z",
              },
            ],
          }),
        };
      }
      if (path === "/api/sessions/new" && method === "POST") {
        return {
          ok: true,
          json: async () => ({ session_id: null }),
        };
      }
      if (path === "/api/window/mode-ack" && method === "POST") {
        return {
          ok: true,
          json: async () => ({ acked: true }),
        };
      }
      if (path === "/api/sessions/sess-older" && method === "DELETE") {
        return {
          ok: true,
          json: async () => ({
            deleted: true,
            id: "sess-older",
            active_session_id: null,
          }),
        };
      }

      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const { result } = renderHook(() =>
      useAlfred({ handleCaptureVisibility: false }),
    );

    await vi.waitFor(() => {
      expect(MockWebSocket.instances).toHaveLength(1);
    });

    await act(async () => {
      MockWebSocket.instances[0].emitOpen();
      await Promise.resolve();
    });

    await act(async () => {
      await result.current.refreshSessions({ hydrateIfEmpty: true });
    });

    expect(result.current.activeSessionId).toBe("sess-latest");
    expect(result.current.sessions).toHaveLength(2);
    expect(result.current.messages.map((m) => m.content)).toEqual([
      "Hello again",
      "Welcome back, sir.",
    ]);
    expect(result.current.messages[0].id).toBe("db-1");

    // Switch to older session.
    await act(async () => {
      await result.current.selectSession("sess-older");
    });
    expect(result.current.activeSessionId).toBe("sess-older");
    expect(result.current.messages.map((m) => m.content)).toEqual(["Old question"]);

    // Delete active session clears activeSessionId and messages.
    await act(async () => {
      await result.current.deleteSession("sess-older");
    });
    expect(result.current.activeSessionId).toBeNull();
    expect(result.current.messages).toEqual([]);
    expect(result.current.sessions.map((s) => s.id)).toEqual(["sess-latest"]);

    // Re-select and reset via startNewChat.
    await act(async () => {
      await result.current.selectSession("sess-older");
    });
    expect(result.current.activeSessionId).toBe("sess-older");

    await act(async () => {
      await result.current.startNewChat();
    });
    expect(result.current.activeSessionId).toBeNull();
    expect(result.current.messages).toEqual([]);

    // Non-orb view (HUD) also handles set_window_mode immediately and acks it so hidden Orb throttling can't stall switches.
    invokeMock.mockClear();
    await act(async () => {
      MockWebSocket.instances[0].emitMessage({
        type: "set_window_mode",
        payload: { mode: "orb", request_id: "req-hud-1" },
      });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(invokeMock).toHaveBeenCalledWith("set_window_mode", {
      mode: "orb",
      requestId: "req-hud-1",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:43210/api/window/mode-ack",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ request_id: "req-hud-1" }),
      }),
    );
  });

  it("bridges set_window_mode WebSocket events to Tauri IPC and acks from the orb view", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const path = new URL(url).pathname;
      if (path === "/api/window/mode-ack") {
        return { ok: true, json: async () => ({ acked: true }) };
      }
      return {
        ok: true,
        json: async () => ({
          llm: {
            online: true,
            model: "Qwen4-35B-A3B",
            vision: true,
            reasoning_efforts: ["low", "high"],
            error: null,
          },
          permissions: {
            microphone: true,
            accessibility: true,
            screen_recording: true,
            all_granted: true,
            instructions: [],
          },
          effort_mode: "auto",
          voice_state: "idle",
          voice_enabled: false,
          aec_active: false,
        }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);

    renderHook(() => useAlfred({ handleCaptureVisibility: true }));
    await vi.waitFor(() => {
      expect(MockWebSocket.instances).toHaveLength(1);
    });

    await act(async () => {
      MockWebSocket.instances[0].emitOpen();
      await Promise.resolve();
    });

    invokeMock.mockClear();
    await act(async () => {
      MockWebSocket.instances[0].emitMessage({
        type: "set_window_mode",
        payload: { mode: "orb", request_id: "req-orb-1" },
      });
      MockWebSocket.instances[0].emitMessage({
        type: "set_window_mode",
        payload: { mode: "hud", request_id: "req-orb-2" },
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(invokeMock).toHaveBeenCalledWith("set_window_mode", {
      mode: "orb",
      requestId: "req-orb-1",
    });
    expect(invokeMock).toHaveBeenCalledWith("set_window_mode", {
      mode: "hud",
      requestId: "req-orb-2",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:43210/api/window/mode-ack",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ request_id: "req-orb-1" }),
      }),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:43210/api/window/mode-ack",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ request_id: "req-orb-2" }),
      }),
    );
  });

  it("withdraws text streamed before a tool call but keeps the steps", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}), text: async () => "" })),
    );
    const { result } = renderHook(() => useAlfred());
    await vi.waitFor(() => {
      expect(MockWebSocket.instances).toHaveLength(1);
    });
    const emit = (event: WsEvent) =>
      act(async () => {
        MockWebSocket.instances[0].emitMessage(event);
      });

    await emit({ type: "token_delta", payload: { delta: "Done!", session_id: "s1" } });
    expect(result.current.messages[0].content).toBe("Done!");
    await emit({ type: "draft_discarded", payload: { session_id: "s1" } });
    expect(result.current.messages[0].content).toBe("");
    await emit({
      type: "tool_call",
      payload: { id: "1", name: "set_volume", arguments_json: "{}", summary: "Set output volume to 20%", session_id: "s1" },
    });
    expect(result.current.messages[0].steps?.[0]).toMatchObject({
      status: "running",
      summary: "Set output volume to 20%",
    });
    const step = {
      id: "1", name: "set_volume", summary: "Set output volume to 20%", status: "error", approval: "",
      duration_ms: 12, arguments: { level: 20 }, result: "No device", kept: true,
    };
    await emit({ type: "tool_result", payload: { step, session_id: "s1" } });
    expect(result.current.messages[0].steps).toEqual([step]);
    await emit({
      type: "tool_call",
      payload: { id: "2", name: "get_time", arguments_json: "{}", summary: "Check time", session_id: "s1" },
    });
    await emit({ type: "token_delta", payload: { delta: "It failed.", session_id: "s1" } });
    await emit({
      type: "turn_complete",
      payload: {
        reply: "It failed.",
        session_id: "s1",
        cancelled: false,
        sources: [{ title: "Bridge opens", url: "https://example.com/a" }],
      },
    });

    expect(result.current.messages).toHaveLength(1);
    expect(result.current.messages[0].content).toBe("It failed.");
    // The second was still running when the reply ended.
    expect(result.current.messages[0].steps?.map((s) => s.status)).toEqual(["error", "cancelled"]);
    expect(result.current.messages[0].sources?.[0].title).toBe("Bridge opens");
  });

  it("moves to a new chat when the user asks for one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}), text: async () => "" })),
    );
    const { result } = renderHook(() => useAlfred());
    await vi.waitFor(() => {
      expect(MockWebSocket.instances).toHaveLength(1);
    });
    const emit = (event: WsEvent) =>
      act(async () => {
        MockWebSocket.instances[0].emitMessage(event);
      });
    const shown = () => result.current.messages.map((m) => m.content);
    const say = async (text: string, reply: string, session_id: string | null, request: string) => {
      await emit({ type: "transcript", payload: { text, command_text: text, source: "wake" } });
      await emit({ type: "new_chat", payload: { session_id, request } });
      await emit({ type: "token_delta", payload: { delta: reply, session_id } });
      await emit({ type: "turn_complete", payload: { reply, session_id, cancelled: false } });
    };

    await emit({ type: "token_delta", payload: { delta: "Old reply", session_id: "s1" } });
    await emit({ type: "turn_complete", payload: { reply: "Old reply", session_id: "s1", cancelled: false } });
    await say("Start a new chat.", "A new chat.", null, "");
    expect(shown()).toEqual(["A new chat."]);
    expect(result.current.activeSessionId).toBeNull();

    await say("Start a new chat and tell me a joke.", "Knock knock.", "s2", "Tell me a joke.");
    expect(shown()).toEqual(["Tell me a joke.", "Knock knock."]);
    expect(result.current.activeSessionId).toBe("s2");
  });

  it("explains a lost reply and stays on the same chat when the backend restarts", async () => {
    const handlers: Record<string, (ev: { payload: unknown }) => void> = {};
    listenMock.mockImplementation((name: string, handler: (ev: { payload: unknown }) => void) => {
      handlers[name] = handler;
      return Promise.resolve(() => {});
    });
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const { port, pathname } = new URL(url);
        calls.push(`${init?.method ?? "GET"} ${port}${pathname}`);
        if (pathname === "/api/chat") {
          return new Promise(() => {});
        }
        const body =
          pathname === "/api/sessions"
            ? { active_session_id: "s1", sessions: [{ id: "s1" }] }
            : { session_id: "s1", messages: [] };
        return { ok: true, json: async () => body };
      }),
    );
    const flush = () => act(async () => void (await new Promise((r) => setTimeout(r, 0))));

    const { result } = renderHook(() => useAlfred());
    await flush();
    await act(async () => result.current.refreshSessions({ hydrateIfEmpty: true }));
    act(() => void result.current.sendMessage("Write the report"));
    act(() =>
      MockWebSocket.instances[0].emitMessage({
        type: "token_delta",
        payload: { delta: "Working on", session_id: "s1" },
      } as WsEvent),
    );
    expect(result.current.sending).toBe(true);

    act(() => handlers.sidecar_status({ payload: { phase: "restarting", message: null } }));
    expect(result.current.sidecarPhase).toBe("restarting");
    expect(result.current.sending).toBe(false);
    expect(result.current.messages.map((m) => m.content)).toEqual([
      "Write the report",
      "Working on",
      expect.stringContaining("I lost that reply"),
    ]);
    expect(result.current.messages.some((m) => m.streaming)).toBe(false);

    act(() => {
      handlers.sidecar_status({ payload: { phase: "ready", message: null } });
      handlers.sidecar_ready({
        payload: { base_url: "http://127.0.0.1:50001", ws_url: "ws://127.0.0.1:50001/ws", token: "b" },
      });
    });
    await flush();
    expect(result.current.sidecarPhase).toBe("ready");
    expect(calls).toContain("POST 50001/api/sessions/s1/select");

    // With nothing in progress, a restart adds no message.
    const count = result.current.messages.length;
    act(() => handlers.sidecar_status({ payload: { phase: "restarting", message: null } }));
    expect(result.current.messages).toHaveLength(count);
    act(() => handlers.sidecar_status({ payload: { phase: "failed", message: "It broke." } }));
    expect(result.current.sidecarError).toBe("It broke.");
  });
});
