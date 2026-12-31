import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextStateFromAudioLevel, shouldHandleCaptureVisibility } from "../hooks/useAlfred";
import { AlfredClient } from "./client";
import type { WsEvent } from "./types";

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

  emitMessage(data: WsEvent): void {
    this.onmessage?.({ data: JSON.stringify(data) } as MessageEvent);
  }
}

describe("AlfredClient", () => {
  const originalFetch = globalThis.fetch;
  const originalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket as unknown as typeof WebSocket);
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("sends Authorization Bearer header on REST requests", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        splash: {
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
        voice_enabled: true,
        aec_active: true,
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    const client = new AlfredClient({
      base_url: "http://127.0.0.1:45678",
      ws_url: "ws://127.0.0.1:45678/ws",
      token: "secret-token-123",
    });

    const status = await client.getStatus();
    expect(status.splash.model).toBe("Qwen4-35B-A3B");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:45678/api/status");
    const headers = new Headers(init?.headers);
    expect(headers.get("Authorization")).toBe("Bearer secret-token-123");
  });

  it("handles hide_for_capture by invoking hide callback before POST /api/window/capture-ack", async () => {
    const callOrder: string[] = [];
    const onHideForCapture = vi.fn(async () => {
      callOrder.push("tauri:hide_for_capture");
    });
    const onRestoreAfterCapture = vi.fn(async () => {
      callOrder.push("tauri:restore_after_capture");
    });

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      callOrder.push(`fetch:${url}`);
      const headers = new Headers(init?.headers);
      expect(headers.get("Authorization")).toBe("Bearer tok-abc");
      return {
        ok: true,
        status: 200,
        json: async () => ({ acked: true }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);

    const client = new AlfredClient(
      {
        base_url: "http://127.0.0.1:50001",
        ws_url: "ws://127.0.0.1:50001/ws",
        token: "tok-abc",
      },
      {
        onHideForCapture,
        onRestoreAfterCapture,
      },
    );

    const events: WsEvent[] = [];
    client.connect((event) => events.push(event));

    expect(MockWebSocket.instances).toHaveLength(1);
    const ws = MockWebSocket.instances[0];
    expect(ws.url).toBe("ws://127.0.0.1:50001/ws?token=tok-abc");

    ws.emitMessage({ type: "hide_for_capture", payload: {} });

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });

    expect(onHideForCapture).toHaveBeenCalledTimes(1);
    expect(callOrder).toEqual([
      "tauri:hide_for_capture",
      "fetch:http://127.0.0.1:50001/api/window/capture-ack",
    ]);

    const [, ackInit] = fetchMock.mock.calls[0];
    expect(ackInit?.method).toBe("POST");

    ws.emitMessage({ type: "restore_after_capture", payload: {} });
    await vi.waitFor(() => {
      expect(onRestoreAfterCapture).toHaveBeenCalledTimes(1);
    });

    expect(events.map((e) => e.type)).toEqual([
      "hide_for_capture",
      "restore_after_capture",
    ]);

    client.disconnect();
    expect(ws.close).toHaveBeenCalled();
  });

  it("posts chat, confirm, effort, voice toggle, stop, and memory delete with Bearer token", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    });
    vi.stubGlobal("fetch", fetchMock);

    const client = new AlfredClient({
      base_url: "http://127.0.0.1:51000",
      ws_url: "ws://127.0.0.1:51000/ws",
      token: "bearer-xyz",
    });

    await client.sendChat("Hello Alfred", "sess-1", "text");
    await client.resolveConfirm("req-1", true);
    await client.setEffort("high");
    await client.toggleVoice(false);
    await client.triggerListen();
    await client.emergencyStop();
    await client.getMemory();
    await client.deleteMemory(42);
    await client.getSessions(25);
    await client.getSessionMessages("sess 1", 100);
    await client.selectSession("sess 1", 150);
    await client.newSession();
    await client.deleteSession("sess 1");
    await client.getLogs(50);
    await client.requestPermission("accessibility");
    await client.getMcpServers();
    await client.addMcpServers({ raw_json: "{}" });
    await client.reloadMcpServer("hyper box");
    await client.updateMcpServer("hyper box", { safety: "confirm" });
    await client.deleteMcpServer("hyper box");
    await client.setVoiceConfig({ voice: "bm_daniel", speed: 1.05 });
    await client.previewVoice({ text: "Hello sir." });
    await client.ackWindowMode("mode-req-1");
    await client.getCodingJobs(20);
    await client.cancelCodingJob("job 1");
    await client.openCodingJobInRex("job 1");

    expect(fetchMock).toHaveBeenCalledTimes(26);
    for (const [, init] of fetchMock.mock.calls) {
      const headers = new Headers(init?.headers);
      expect(headers.get("Authorization")).toBe("Bearer bearer-xyz");
    }

    expect(fetchMock.mock.calls[0][0]).toBe("http://127.0.0.1:51000/api/chat");
    expect(fetchMock.mock.calls[1][0]).toBe("http://127.0.0.1:51000/api/confirm");
    expect(fetchMock.mock.calls[2][0]).toBe("http://127.0.0.1:51000/api/config/effort");
    expect(fetchMock.mock.calls[3][0]).toBe("http://127.0.0.1:51000/api/voice/toggle");
    expect(fetchMock.mock.calls[4][0]).toBe("http://127.0.0.1:51000/api/voice/listen");
    expect(fetchMock.mock.calls[5][0]).toBe("http://127.0.0.1:51000/api/stop");
    expect(fetchMock.mock.calls[6][0]).toBe("http://127.0.0.1:51000/api/memory");
    expect(fetchMock.mock.calls[7][0]).toBe("http://127.0.0.1:51000/api/memory/42");
    expect(fetchMock.mock.calls[7][1]?.method).toBe("DELETE");
    expect(fetchMock.mock.calls[8][0]).toBe("http://127.0.0.1:51000/api/sessions?limit=25");
    expect(fetchMock.mock.calls[9][0]).toBe(
      "http://127.0.0.1:51000/api/sessions/sess%201/messages?limit=100",
    );
    expect(fetchMock.mock.calls[10][0]).toBe(
      "http://127.0.0.1:51000/api/sessions/sess%201/select?limit=150",
    );
    expect(fetchMock.mock.calls[10][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[11][0]).toBe("http://127.0.0.1:51000/api/sessions/new");
    expect(fetchMock.mock.calls[11][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[12][0]).toBe(
      "http://127.0.0.1:51000/api/sessions/sess%201",
    );
    expect(fetchMock.mock.calls[12][1]?.method).toBe("DELETE");
    expect(fetchMock.mock.calls[13][0]).toBe("http://127.0.0.1:51000/api/logs?limit=50");
    expect(fetchMock.mock.calls[14][0]).toBe(
      "http://127.0.0.1:51000/api/permissions/request",
    );
    expect(fetchMock.mock.calls[14][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[15][0]).toBe("http://127.0.0.1:51000/api/mcp/servers");
    expect(fetchMock.mock.calls[16][0]).toBe("http://127.0.0.1:51000/api/mcp/servers");
    expect(fetchMock.mock.calls[16][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[17][0]).toBe(
      "http://127.0.0.1:51000/api/mcp/servers/hyper%20box/reload",
    );
    expect(fetchMock.mock.calls[17][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[18][0]).toBe(
      "http://127.0.0.1:51000/api/mcp/servers/hyper%20box/update",
    );
    expect(fetchMock.mock.calls[18][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[19][0]).toBe(
      "http://127.0.0.1:51000/api/mcp/servers/hyper%20box",
    );
    expect(fetchMock.mock.calls[19][1]?.method).toBe("DELETE");
    expect(fetchMock.mock.calls[20][0]).toBe("http://127.0.0.1:51000/api/voice/config");
    expect(fetchMock.mock.calls[20][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[21][0]).toBe("http://127.0.0.1:51000/api/voice/preview");
    expect(fetchMock.mock.calls[21][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[22][0]).toBe("http://127.0.0.1:51000/api/window/mode-ack");
    expect(fetchMock.mock.calls[22][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[23][0]).toBe(
      "http://127.0.0.1:51000/api/coding/jobs?limit=20",
    );
    expect(fetchMock.mock.calls[24][0]).toBe(
      "http://127.0.0.1:51000/api/coding/jobs/job%201/cancel",
    );
    expect(fetchMock.mock.calls[24][1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[25][0]).toBe(
      "http://127.0.0.1:51000/api/coding/jobs/job%201/open",
    );
    expect(fetchMock.mock.calls[25][1]?.method).toBe("POST");
  });

  it("refuses REST and WS calls when token is empty", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const client = new AlfredClient({
      base_url: "http://127.0.0.1:0",
      ws_url: "ws://127.0.0.1:0/ws",
      token: "",
    });

    expect(client.hasValidToken).toBe(false);
    await expect(client.getStatus()).rejects.toThrow(/token is unavailable/i);
    client.connect(() => {});
    expect(MockWebSocket.instances).toHaveLength(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("skips capture-hide IPC and ack on non-orb views when handleCaptureVisibility is false", async () => {
    const onHideForCapture = vi.fn();
    const onRestoreAfterCapture = vi.fn();
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const client = new AlfredClient(
      {
        base_url: "http://127.0.0.1:50002",
        ws_url: "ws://127.0.0.1:50002/ws",
        token: "tok-non-orb",
      },
      {
        handleCaptureVisibility: false,
        onHideForCapture,
        onRestoreAfterCapture,
      },
    );

    const events: WsEvent[] = [];
    client.connect((event) => events.push(event));
    const ws = MockWebSocket.instances[0];

    ws.emitMessage({ type: "hide_for_capture", payload: {} });
    ws.emitMessage({ type: "restore_after_capture", payload: {} });
    await Promise.resolve();

    expect(onHideForCapture).not.toHaveBeenCalled();
    expect(onRestoreAfterCapture).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(events.map((e) => e.type)).toEqual([
      "hide_for_capture",
      "restore_after_capture",
    ]);

    expect(shouldHandleCaptureVisibility("")).toBe(true);
    expect(shouldHandleCaptureVisibility("?view=orb")).toBe(true);
    expect(shouldHandleCaptureVisibility("?view=hud")).toBe(false);
    expect(shouldHandleCaptureVisibility("?view=confirm")).toBe(false);

    client.disconnect();
  });

  it("keeps stopped state when audio_level arrives with idle", () => {
    expect(nextStateFromAudioLevel("stopped", "idle")).toBe("stopped");
    expect(nextStateFromAudioLevel("stopped", "listening")).toBe("stopped");
    expect(nextStateFromAudioLevel("idle", "listening")).toBe("listening");
    expect(nextStateFromAudioLevel("listening", undefined)).toBe("listening");
  });
});
