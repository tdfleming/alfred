import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UseAlfredResult } from "../hooks/useAlfred";
import type {
  ActionLogEntry,
  ChatMessage,
  CodingJobRecord,
  WebsiteStatus,
  ConfirmRequest,
  MCPServerStatus,
  MemoryFact,
  SessionSummary,
  TelemetrySnapshot,
} from "../lib/types";
import { HudWindow } from "../windows/HudWindow";

const invokeMock = vi.fn();

vi.mock("@tauri-apps/api/core", () => ({
  invoke: (...args: unknown[]) => invokeMock(...args),
}));

vi.mock("../hooks/useUpdater", () => ({
  useUpdater: () => ({ status: null, check: vi.fn(), install: vi.fn() }),
}));

const useAlfredMock = vi.fn<() => UseAlfredResult>();

vi.mock("../hooks/useAlfred", () => ({
  useAlfred: () => useAlfredMock(),
}));

function makeAlfredState(overrides: Partial<UseAlfredResult> = {}): UseAlfredResult {
  const logs: ActionLogEntry[] = [
    {
      id: 1,
      timestamp: "2026-12-30T18:10:00Z",
      tool_name: "set_volume",
      safety_tier: "safe",
      decision: "auto",
      status: "ok",
      duration_ms: 120,
      args_redacted: { level: 50 },
      summary: "Set volume to 50%",
    },
  ];
  const memories: MemoryFact[] = [
    { id: 7, content: "Prefers dark mode", created_at: "2026-12-30T18:00:00Z" },
    { id: 8, content: "Uses uv + pnpm", created_at: "2026-12-30T18:05:00Z" },
  ];
  const messages: ChatMessage[] = [
    {
      id: "m1",
      role: "user",
      content: "What's on my screen?",
      createdAt: "2026-12-30T18:11:00Z",
    },
    {
      id: "m2",
      role: "assistant",
      content: "You have VS Code open with Alfred.",
      streaming: true,
      createdAt: "2026-12-30T18:11:02Z",
    },
  ];
  const sessions: SessionSummary[] = [
    {
      id: "sess-latest",
      title: "What's on my screen?",
      created_at: "2026-12-30T18:11:00Z",
      updated_at: "2026-12-30T18:11:02Z",
      message_count: 2,
    },
    {
      id: "sess-older",
      title: "Morning briefing",
      created_at: "2026-12-29T09:00:00Z",
      updated_at: "2026-12-29T09:15:00Z",
      message_count: 1,
    },
  ];

  const mcpServers: MCPServerStatus[] = [
    {
      name: "hyperbox",
      command: "/Applications/Hyperbox.app/Contents/MacOS/hyperbox",
      args_redacted: ["mcp", "--key", "[REDACTED]"],
      env_keys: [],
      enabled: true,
      safety: "smart",
      public_web: false,
      connected: true,
      error: null,
      tools: [
        {
          name: "list_emails",
          registered_name: "mcp_hyperbox_list_emails",
          description: "List recent emails",
          safety_tier: "safe",
          destructive: false,
        },
        {
          name: "send_email",
          registered_name: "mcp_hyperbox_send_email",
          description: "Send an email",
          safety_tier: "confirm",
          destructive: false,
        },
      ],
    },
  ];

  return {
    connected: true,
    sidecarError: null,
    sidecarPhase: "ready",
    restartSidecar: vi.fn().mockResolvedValue(undefined),
    lastError: null,
    state: "listening",
    audioLevel: 0.4,
    transcript: "Listening, sir...",
    status: null,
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
    effortMode: "auto",
    voiceEnabled: true,
    aecActive: true,
    ttsVoice: "bm_george",
    ttsSpeed: 1.0,
    ttsEngine: "kokoro",
    availableVoices: [
      { id: "bm_george", label: "George · British, warm" },
      { id: "bm_daniel", label: "Daniel · British, crisp" },
    ],
    messages,
    sessions,
    activeSessionId: "sess-latest",
    pendingConfirm: null,
    memories,
    mcpServers,
    codingActions: {
      review: vi.fn(), checkAgain: vi.fn(), sendBack: vi.fn(), use: vi.fn(), discard: vi.fn(), answer: vi.fn(),
      projects: vi.fn().mockResolvedValue([]),
    },
    codingJobs: [] as CodingJobRecord[],
    activeProject: "/Users/tony/Projects/Alfred",
    website: null as WebsiteStatus | null,
    changeWebsite: vi.fn().mockResolvedValue(undefined),
    logs,
    sending: false,
    sendMessage: vi.fn().mockResolvedValue(undefined),
    refreshSessions: vi.fn().mockResolvedValue(undefined),
    selectSession: vi.fn().mockResolvedValue(undefined),
    startNewChat: vi.fn().mockResolvedValue(undefined),
    deleteSession: vi.fn().mockResolvedValue(undefined),
    history: { search: vi.fn(), updateChat: vi.fn(), openNote: vi.fn(), updateMemory: vi.fn() },
    skills: [
      {
        id: "built-in/research", name: "research", description: "Compare pages",
        source: "built-in", on: true, problem: "", changed: [], hidden: false,
      },
      {
        id: "claude/rex", name: "rex", description: "Off", source: "claude",
        on: false, problem: "", changed: [], hidden: false,
      },
    ],
    skillActions: {
      refresh: vi.fn().mockResolvedValue(undefined), review: vi.fn(), setOn: vi.fn(),
      add: vi.fn(), reveal: vi.fn(),
    },
    serviceActions: { load: vi.fn().mockResolvedValue({}), check: vi.fn() },
    folderActions: { list: vi.fn().mockResolvedValue([]), add: vi.fn(), remove: vi.fn() },
    openFile: vi.fn().mockResolvedValue(undefined),
    refreshMcpServers: vi.fn().mockResolvedValue(undefined),
    addMcpServers: vi.fn().mockResolvedValue(undefined),
    reloadMcpServer: vi.fn().mockResolvedValue(undefined),
    updateMcpServer: vi.fn().mockResolvedValue(undefined),
    deleteMcpServer: vi.fn().mockResolvedValue(undefined),
    refreshCodingJobs: vi.fn().mockResolvedValue(undefined),
    cancelCodingJob: vi.fn().mockResolvedValue(undefined),
    openCodingJobInRex: vi.fn().mockResolvedValue(undefined),
    resolveConfirm: vi.fn().mockResolvedValue(undefined),
    toggleVoice: vi.fn().mockResolvedValue(undefined),
    triggerListen: vi.fn().mockResolvedValue(undefined),
    previewVoice: vi.fn().mockResolvedValue(undefined),
    emergencyStop: vi.fn().mockResolvedValue(undefined),
    refreshStatus: vi.fn().mockResolvedValue(undefined),
    requestPermission: vi.fn().mockResolvedValue(undefined),
    refreshMemory: vi.fn().mockResolvedValue(undefined),
    deleteMemory: vi.fn().mockResolvedValue(undefined),
    refreshLogs: vi.fn().mockResolvedValue(undefined),
    clearError: vi.fn(),
    approvals: { load: vi.fn(), add: vi.fn(), remove: vi.fn() },
    settingsRevision: 0,
    loadSettings: vi.fn().mockResolvedValue({ settings: {}, restart_required: [], problems: {} }),
    saveSettings: vi.fn(),
    testModel: vi.fn(),
    ...overrides,
  };
}

describe("HudWindow", () => {
  it("offers a restart when the backend has failed", async () => {
    const restartSidecar = vi.fn().mockResolvedValue(undefined);
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        connected: false,
        sidecarError: "Alfred's backend keeps stopping unexpectedly.",
        sidecarPhase: "failed",
        restartSidecar,
      }),
    );
    render(<HudWindow />);
    fireEvent.click(screen.getByRole("button", { name: "Restart" }));
    await act(async () => Promise.resolve());
    expect(restartSidecar).toHaveBeenCalledOnce();
  });

  it("closes a dialog opened from settings before settings itself", async () => {
    render(<HudWindow />);
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    fireEvent.click(screen.getByRole("button", { name: "Privacy" }));
    fireEvent.click(screen.getByRole("button", { name: "Manage MCP servers" }));
    expect(screen.getAllByRole("dialog")).toHaveLength(2);
    await act(async () => {
      fireEvent.keyDown(window, { key: "Escape" });
    });
    expect(screen.getAllByRole("dialog")).toEqual([
      screen.getByRole("dialog", { name: "Settings" }),
    ]);
  });

  it("opens settings and lets Escape close them without collapsing the HUD", async () => {
    render(<HudWindow />);
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByRole("dialog", { name: "Settings" })).toBeInTheDocument();
    await act(async () => {
      fireEvent.keyDown(window, { key: "Escape" });
    });
    expect(screen.queryByRole("dialog", { name: "Settings" })).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalledWith("set_window_mode", { mode: "orb" });
  });

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-30T18:12:00.000Z"));
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ =
      {};
    invokeMock.mockReset();
    invokeMock.mockImplementation((cmd: string): Promise<unknown> => {
      if (cmd === "get_system_telemetry") {
        const snap: TelemetrySnapshot = {
          cpu_percent: 14.2,
          ram_used_gb: 28,
          ram_total_gb: 64,
          battery_percent: 92,
        };
        return Promise.resolve(snap);
      }
      return Promise.resolve(undefined);
    });
    useAlfredMock.mockReturnValue(makeAlfredState());
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> })
      .__TAURI_INTERNALS__;
  });

  it("renders HudHeader with model, Vision badge, Offline state, and Orb collapse button", async () => {
    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.getByText(/ALFRED/)).toBeInTheDocument();
    expect(screen.getByText(/Qwen4-35B-A3B/)).toBeInTheDocument();
    expect(screen.getByText(/Vision ✓/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /orb/i }));
    expect(invokeMock).toHaveBeenCalledWith("set_window_mode", { mode: "orb" });
  });

  it("shows Offline badge in HudHeader when the model server is offline", async () => {
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        llm: {
          online: false,
          model: "Qwen4-35B-A3B",
          vision: false,
          reasoning_efforts: [],
          error: "Connection refused",
        },
      }),
    );

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.getByText(/Offline/)).toBeInTheDocument();
    expect(screen.queryByText(/Vision ✓/)).not.toBeInTheDocument();
  });

  it.each([
    [{ online: true, problem: "model_not_found" as const }, "Model not found"],
    [{ online: false, problem: "key_rejected" as const }, "API key rejected"],
    [{ online: true }, "[Vision ?]"],
  ])("shows what is known about the model server: %o", async (status, label) => {
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        llm: { model: "m", vision: null, reasoning_efforts: [], error: null, ...status },
      }),
    );
    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("polls get_system_telemetry every 2s, shows TCC pills with System Settings guidance on missing permissions, and wires Voice/Stop", async () => {
    const toggleVoice = vi.fn().mockResolvedValue(undefined);
    const emergencyStop = vi.fn().mockResolvedValue(undefined);
    const requestPermission = vi.fn().mockResolvedValue(undefined);
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        toggleVoice,
        emergencyStop,
        requestPermission,
        permissions: {
          microphone: true,
          accessibility: false,
          screen_recording: false,
          all_granted: false,
          instructions: [
            "Enable Accessibility for Alfred in System Settings → Privacy & Security → Accessibility.",
            "Enable Screen Recording for Alfred in System Settings → Privacy & Security → Screen Recording.",
          ],
        },
      }),
    );

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(invokeMock).toHaveBeenCalledWith("get_system_telemetry");
    expect(screen.getByText("14%")).toBeInTheDocument();
    expect(screen.getByText(/28\/64 GB/)).toBeInTheDocument();
    expect(screen.getByText("92%")).toBeInTheDocument();

    // Advance 2 seconds and verify a second telemetry poll fires
    invokeMock.mockImplementationOnce(() =>
      Promise.resolve({
        cpu_percent: 37,
        ram_used_gb: 30,
        ram_total_gb: 64,
        battery_percent: null,
      } satisfies TelemetrySnapshot),
    );
    await act(async () => {
      vi.advanceTimersByTime(2000);
      await Promise.resolve();
    });
    expect(screen.getByText("37%")).toBeInTheDocument();
    expect(screen.queryByText("92%")).not.toBeInTheDocument();

    // TCC pills & System Settings guidance (clickable!)
    expect(screen.getByText("Mic")).toBeInTheDocument();
    expect(screen.getByText("Access.")).toBeInTheDocument();
    expect(screen.getByText("Screen")).toBeInTheDocument();
    expect(
      screen.getByText(/Enable Screen Recording for Alfred/),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText(/System Settings → Privacy & Security/).length,
    ).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getByRole("button", { name: /Access\./i }));
    expect(requestPermission).toHaveBeenCalledWith("accessibility");

    // Controls: Voice toggle, Opt+Space hint, Stop ⌃⌥Q
    expect(screen.getByText(/Opt\+Space: Listen/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Voice:/i }));
    expect(toggleVoice).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /stop/i }));
    expect(emergencyStop).toHaveBeenCalledTimes(1);
  });

  it("streams chat messages, sends user input, and renders inline ConfirmCard when pendingConfirm is set", async () => {
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    const resolveConfirm = vi.fn().mockResolvedValue(undefined);
    const pendingConfirm: ConfirmRequest = {
      request_id: "confirm-99",
      tool_name: "mouse_click",
      summary: 'Click "Run Tests" at (842, 120)',
      args_redacted: { x: 842, y: 120, button: "left" },
      destructive: false,
      expires_at: Date.now() / 1000 + 52,
    };

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "awaiting_confirmation",
        sendMessage,
        resolveConfirm,
        pendingConfirm,
      }),
    );

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.getByRole("img", { name: /Alfred orb/i })).toBeInTheDocument();
    expect(screen.getByText("What's on my screen?")).toBeInTheDocument();
    expect(screen.getByText("You have VS Code open with Alfred.")).toBeInTheDocument();

    // Inline ConfirmCard
    expect(screen.getByText(/Confirm: mouse_click/)).toBeInTheDocument();
    expect(screen.getByText('Click "Run Tests" at (842, 120)')).toBeInTheDocument();
    expect(screen.getByText("52s")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /allow/i }));
    expect(resolveConfirm).toHaveBeenCalledWith("confirm-99", true);
    fireEvent.click(screen.getByRole("button", { name: /deny/i }));
    expect(resolveConfirm).toHaveBeenCalledWith("confirm-99", false);

    // Typed chat submission
    const input = screen.getByPlaceholderText(/type a message/i);
    fireEvent.change(input, { target: { value: "Open Xcode" } });
    fireEvent.submit(input.closest("form")!);
    expect(sendMessage).toHaveBeenCalledWith("Open Xcode");
  });

  it("switches SideDrawer between Logs and Memory and supports deleting facts", async () => {
    const deleteMemory = vi.fn().mockResolvedValue(undefined);
    useAlfredMock.mockReturnValue(makeAlfredState({ deleteMemory }));

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.getByText(/set_volume/)).toBeInTheDocument();
    expect(screen.getByText(/Set volume to 50%/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /memory/i }));
    expect(screen.getByText("Prefers dark mode")).toBeInTheDocument();
    expect(screen.getByText("Uses uv + pnpm")).toBeInTheDocument();

    const deleteButtons = screen.getAllByRole("button", { name: /delete fact/i });
    fireEvent.click(deleteButtons[0]);
    expect(deleteMemory).toHaveBeenCalledWith(7);
  });

  it("collapses back to Orb when Escape is pressed", async () => {
    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    fireEvent.keyDown(window, { key: "Escape" });
    expect(invokeMock).toHaveBeenCalledWith("set_window_mode", { mode: "orb" });
  });

  it("renders safely outside Tauri runtime without invoking IPC", () => {
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> })
      .__TAURI_INTERNALS__;
    render(<HudWindow />);

    fireEvent.click(screen.getByRole("button", { name: /orb/i }));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it("gates get_system_telemetry polling on document visibility and refreshes immediately when shown", async () => {
    let hidden = true;
    const originalHiddenDesc = Object.getOwnPropertyDescriptor(document, "hidden");
    Object.defineProperty(document, "hidden", {
      configurable: true,
      get: () => hidden,
    });

    try {
      render(<HudWindow />);
      await act(async () => {
        await Promise.resolve();
      });

      // Hidden at launch: no telemetry calls even after 4 seconds
      expect(invokeMock).not.toHaveBeenCalledWith("get_system_telemetry");
      await act(async () => {
        vi.advanceTimersByTime(4000);
        await Promise.resolve();
      });
      expect(invokeMock).not.toHaveBeenCalledWith("get_system_telemetry");

      // Show HUD: immediately polls telemetry, then polls every 2s
      hidden = false;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await Promise.resolve();
      });
      expect(invokeMock).toHaveBeenCalledWith("get_system_telemetry");
      expect(screen.getByText("14%")).toBeInTheDocument();

      const callsAfterVisible = invokeMock.mock.calls.filter(
        ([cmd]) => cmd === "get_system_telemetry",
      ).length;

      await act(async () => {
        vi.advanceTimersByTime(2000);
        await Promise.resolve();
      });
      expect(
        invokeMock.mock.calls.filter(([cmd]) => cmd === "get_system_telemetry").length,
      ).toBe(callsAfterVisible + 1);

      // Hide HUD again: polling pauses
      const callsBeforeHide = invokeMock.mock.calls.filter(
        ([cmd]) => cmd === "get_system_telemetry",
      ).length;
      hidden = true;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        vi.advanceTimersByTime(6000);
        await Promise.resolve();
      });
      expect(
        invokeMock.mock.calls.filter(([cmd]) => cmd === "get_system_telemetry").length,
      ).toBe(callsBeforeHide);
    } finally {
      if (originalHiddenDesc) {
        Object.defineProperty(document, "hidden", originalHiddenDesc);
      } else {
        delete (document as unknown as { hidden?: boolean }).hidden;
      }
    }
  });

  it("refreshes Logs and Memory when a voice turn settles without changing messages.length", async () => {
    const refreshLogs = vi.fn().mockResolvedValue(undefined);
    const refreshMemory = vi.fn().mockResolvedValue(undefined);
    const baseMessages: ChatMessage[] = [
      {
        id: "v1",
        role: "user",
        content: "Set volume to 50",
        createdAt: "2026-12-30T18:11:00Z",
      },
      {
        id: "v2",
        role: "assistant",
        content: "Done",
        streaming: true,
        createdAt: "2026-12-30T18:11:01Z",
      },
    ];

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "speaking",
        sending: false,
        messages: baseMessages,
        refreshLogs,
        refreshMemory,
      }),
    );

    const { rerender } = render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(refreshLogs).toHaveBeenCalledTimes(1);
    expect(refreshMemory).toHaveBeenCalledTimes(1);

    // Voice turn settles: state moves from speaking -> idle and turn_complete updates
    // the existing streaming message in place (messages.length unchanged, sending still false).
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "idle",
        sending: false,
        messages: [
          baseMessages[0],
          { ...baseMessages[1], content: "Done, sir.", streaming: false },
        ],
        refreshLogs,
        refreshMemory,
      }),
    );

    rerender(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    expect(refreshLogs).toHaveBeenCalledTimes(2);
    expect(refreshMemory).toHaveBeenCalledTimes(2);
  });

  it("renders assistant GFM markdown cleanly and sanitizes unsafe links", () => {
    const markdown = [
      "## Summary",
      "",
      "Here is **bold text** and `inline_code`.",
      "",
      "- Item one",
      "- Item two",
      "",
      "```python",
      "print('hello')",
      "```",
      "",
      "| Name | Value |",
      "| --- | --- |",
      "| Model | Qwen |",
      "",
      "[Safe link](https://example.com) and [Bad link](javascript:alert(1))",
    ].join("\n");

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        messages: [
          {
            id: "md1",
            role: "assistant",
            content: markdown,
            createdAt: "2026-12-30T18:11:00Z",
          },
        ],
      }),
    );

    const { container } = render(<HudWindow />);

    expect(screen.getByRole("heading", { level: 2, name: "Summary" })).toBeInTheDocument();
    expect(screen.getByText("bold text").tagName).toBe("STRONG");
    expect(screen.getByText("inline_code").tagName).toBe("CODE");
    expect(container.querySelector("ul")?.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("pre code")).toHaveTextContent("print('hello')");
    expect(container.querySelector("table")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Name" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Qwen" })).toBeInTheDocument();

    const safeLink = screen.getByRole("link", { name: "Safe link" });
    expect(safeLink).toHaveAttribute("href", "https://example.com/");
    expect(screen.queryByRole("link", { name: "Bad link" })).not.toBeInTheDocument();
    expect(screen.getByText("Bad link").tagName).toBe("SPAN");
  });

  it("offers the skills that are on after a slash, without sending a half-typed name", () => {
    const sendMessage = vi.fn();
    useAlfredMock.mockReturnValue(makeAlfredState({ sendMessage, sending: false, messages: [] }));
    render(<HudWindow />);
    const input = screen.getByLabelText("Message Alfred");
    const type = (value: string) => fireEvent.change(input, { target: { value } });

    type("/r");
    const menu = within(screen.getByRole("list", { name: "Skills" }));
    expect(menu.getAllByRole("button")).toHaveLength(1);
    fireEvent.submit(input.closest("form")!);
    expect(sendMessage).not.toHaveBeenCalled();
    expect(input).toHaveValue("/research ");
    expect(screen.queryByRole("list", { name: "Skills" })).not.toBeInTheDocument();

    type("/research heat pumps");
    fireEvent.submit(input.closest("form")!);
    expect(sendMessage).toHaveBeenCalledWith("/research heat pumps");
  });

  it("lists only the pages that were really opened as sources", () => {
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        messages: [
          {
            id: "a1",
            role: "assistant",
            content: "It opened in May. See also [another page](https://example.org/unread).",
            sources: [{ title: "Bridge opens", url: "https://example.com/news/bridge" }],
            createdAt: "2026-12-31T18:11:00Z",
          },
        ],
      }),
    );

    render(<HudWindow />);

    const sources = within(screen.getByRole("list", { name: "Sources" }));
    expect(sources.getAllByRole("link")).toHaveLength(1);
    expect(sources.getByRole("link", { name: "Bridge opens" })).toHaveAttribute(
      "href",
      "https://example.com/news/bridge",
    );
    expect(sources.getByText("example.com")).toBeInTheDocument();
  });

  it("opens a file that a reply used", () => {
    const openFile = vi.fn().mockResolvedValue(undefined);
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        openFile,
        messages: [
          {
            id: "a1",
            role: "assistant",
            content: "Sixty days, from Lease.pdf, page 37.",
            sources: [{ title: "Lease.pdf, page 37", path: "/Users/me/Home/Lease.pdf" }],
            createdAt: "2026-12-31T18:11:00Z",
          },
        ],
      }),
    );

    render(<HudWindow />);

    const sources = within(screen.getByRole("list", { name: "Sources" }));
    expect(sources.getByText("Home")).toBeInTheDocument();
    fireEvent.click(sources.getByRole("button", { name: "Lease.pdf, page 37" }));
    expect(openFile).toHaveBeenCalledWith("/Users/me/Home/Lease.pdf");
  });

  it("hydrates sessions on connect, refreshes on turn settle, and wires New Chat and Chats tab", async () => {
    const refreshSessions = vi.fn().mockResolvedValue(undefined);
    const selectSession = vi.fn().mockResolvedValue(undefined);
    const startNewChat = vi.fn().mockResolvedValue(undefined);
    const deleteSession = vi.fn().mockResolvedValue(undefined);

    const idleMessages: ChatMessage[] = [
      {
        id: "m1",
        role: "user",
        content: "What's on my screen?",
        streaming: false,
        createdAt: "2026-12-30T18:11:00Z",
      },
    ];

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "idle",
        sending: false,
        messages: idleMessages,
        refreshSessions,
        selectSession,
        startNewChat,
        deleteSession,
      }),
    );

    const { rerender } = render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    // Initial connect triggers one-time hydration.
    expect(refreshSessions).toHaveBeenCalledWith({ hydrateIfEmpty: true });

    // + New button triggers startNewChat when idle.
    const newBtn = screen.getByRole("button", { name: /new chat/i });
    expect(newBtn).toBeEnabled();
    fireEvent.click(newBtn);
    expect(startNewChat).toHaveBeenCalledTimes(1);

    // Switch to Chats tab in SideDrawer.
    fireEvent.click(screen.getByRole("tab", { name: /chats/i }));
    expect(refreshSessions).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Morning briefing")).toBeInTheDocument();
    expect(screen.getByText(/2 msgs/)).toBeInTheDocument();
    expect(screen.getByText(/1 msg · Dec 29/)).toBeInTheDocument();

    const activeBtn = screen.getByRole("button", { name: /^What's on my screen\?/i });
    expect(activeBtn).toHaveAttribute("aria-current", "true");

    fireEvent.click(screen.getByRole("button", { name: /^Morning briefing/i }));
    expect(selectSession).toHaveBeenCalledWith("sess-older");

    fireEvent.click(screen.getByRole("button", { name: /Delete chat: Morning briefing/i }));
    expect(deleteSession).toHaveBeenCalledWith("sess-older");

    // Disable + New and switching while sending/streaming.
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "thinking",
        sending: true,
        messages: idleMessages,
        refreshSessions,
        selectSession,
        startNewChat,
        deleteSession,
      }),
    );
    rerender(<HudWindow />);
    expect(screen.getByRole("button", { name: /new chat/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /^Morning briefing/i })).toBeDisabled();

    // Settled turn refreshes sessions without hydrateIfEmpty.
    useAlfredMock.mockReturnValue(
      makeAlfredState({
        state: "idle",
        sending: false,
        messages: idleMessages,
        refreshSessions,
        selectSession,
        startNewChat,
        deleteSession,
      }),
    );
    rerender(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(refreshSessions).toHaveBeenLastCalledWith();
  });

  it("opens MCP Integrations modal, lists redacted server/tools, adds JSON, updates/reloads/deletes, and closes on Escape without collapsing", async () => {
    const refreshMcpServers = vi.fn().mockResolvedValue(undefined);
    const addMcpServers = vi.fn().mockResolvedValue(undefined);
    const reloadMcpServer = vi.fn().mockResolvedValue(undefined);
    const updateMcpServer = vi.fn().mockResolvedValue(undefined);
    const deleteMcpServer = vi.fn().mockResolvedValue(undefined);

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        refreshMcpServers,
        addMcpServers,
        reloadMcpServer,
        updateMcpServer,
        deleteMcpServer,
      }),
    );

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    const mcpBtn = screen.getByRole("button", { name: /MCP Integrations/i });
    expect(mcpBtn).toHaveTextContent("MCP (1)");
    fireEvent.click(mcpBtn);

    expect(screen.getByRole("dialog", { name: /MCP Integrations/i })).toBeInTheDocument();
    expect(screen.getByText("hyperbox")).toBeInTheDocument();
    expect(screen.getByText(/Connected · 2 tools/)).toBeInTheDocument();
    expect(screen.getByText(/\[REDACTED\]/)).toBeInTheDocument();

    // Expand tools list.
    fireEvent.click(screen.getByRole("button", { name: /View tools/i }));
    expect(screen.getByText("list_emails")).toBeInTheDocument();
    expect(screen.getByText("send_email")).toBeInTheDocument();

    // Change safety, reload, disable, delete.
    await act(async () => {
      fireEvent.change(screen.getByRole("combobox", { name: /Safety mode for hyperbox/i }), {
        target: { value: "confirm" },
      });
      await Promise.resolve();
    });
    expect(updateMcpServer).toHaveBeenCalledWith("hyperbox", { safety: "confirm" });

    await act(async () => {
      fireEvent.click(screen.getByLabelText("Public web for hyperbox"));
      await Promise.resolve();
    });
    expect(updateMcpServer).toHaveBeenCalledWith("hyperbox", { public_web: true });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reload" }));
      await Promise.resolve();
    });
    expect(reloadMcpServer).toHaveBeenCalledWith("hyperbox");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Disable" }));
      await Promise.resolve();
    });
    expect(updateMcpServer).toHaveBeenCalledWith("hyperbox", { enabled: false });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Remove server hyperbox/i }));
      await Promise.resolve();
    });
    expect(deleteMcpServer).toHaveBeenCalledWith("hyperbox");

    // Add via Paste JSON.
    const textarea = screen.getByRole("textbox", { name: /MCP JSON snippet/i });
    fireEvent.change(textarea, {
      target: { value: '{"mcpServers":{"linear":{"command":"npx","args":["linear-mcp"]}}}' },
    });
    await act(async () => {
      fireEvent.submit(textarea.closest("form")!);
      await Promise.resolve();
    });
    expect(addMcpServers).toHaveBeenCalledWith({
      raw_json: '{"mcpServers":{"linear":{"command":"npx","args":["linear-mcp"]}}}',
      safety: "smart",
    });

    // Escape closes the modal and does NOT collapse to Orb.
    invokeMock.mockClear();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: /MCP Integrations/i })).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalledWith("set_window_mode", { mode: "orb" });
  });

  it("keeps saved settings out of the HUD and in the settings screen", async () => {
    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Voice: ON/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Settings" })).toBeInTheDocument();
  });

  it("says which website is open, and can show or close it", () => {
    const changeWebsite = vi.fn();
    const state = makeAlfredState({
      website: { open: true, site: "ikea.com", yours: false },
      changeWebsite,
    });
    useAlfredMock.mockReturnValue(state);
    const { rerender } = render(<HudWindow />);
    expect(screen.getByText("Alfred has ikea.com open.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show window" }));
    fireEvent.click(screen.getByRole("button", { name: "Close it" }));
    expect(changeWebsite.mock.calls).toEqual([["show"], ["close"]]);

    useAlfredMock.mockReturnValue(
      makeAlfredState({ website: { open: true, site: "ikea.com", yours: true } }),
    );
    rerender(<HudWindow />);
    expect(screen.getByText(/ikea.com is yours to finish/)).toBeInTheDocument();
    useAlfredMock.mockReturnValue(
      makeAlfredState({ website: { open: false, site: "", yours: false } }),
    );
    rerender(<HudWindow />);
    expect(screen.queryByText(/ikea.com/)).not.toBeInTheDocument();
  });

  it("says when a coding agent is waiting, and opens its question", () => {
    const job: CodingJobRecord = {
      id: "j1", agent: "claude", mode: "edit", project_path: "/p/shop", prompt: "Tidy up",
      status: "running", cli_session_id: null, rex_session_id: null, rex_block_id: null, output: "",
      error: "", exit_code: null, created_at: "", started_at: null, finished_at: null, steps: [],
      work_copy: null, snapshot: "", tests: null, outcome: "",
      request: {
        id: "r1", kind: "permission", title: "Run this command?", detail: "make clean", folder: "/c",
        reason: "", warnings: [], questions: [], expires_at: Date.now() / 1000 + 900,
      },
    };
    useAlfredMock.mockReturnValue(makeAlfredState({ codingJobs: [job] }));
    render(<HudWindow />);
    expect(screen.getByText("claude is waiting for your answer.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Answer" }));
    expect(screen.getByText("make clean")).toBeInTheDocument();
    expect(screen.queryByText("claude is waiting for your answer.")).not.toBeInTheDocument();
  });

  it("opens Coding Jobs modal, shows running count, expands details, triggers Open in Rex and Cancel, and closes on Escape", async () => {
    const refreshCodingJobs = vi.fn().mockResolvedValue(undefined);
    const cancelCodingJob = vi.fn().mockResolvedValue(undefined);
    const openCodingJobInRex = vi.fn().mockResolvedValue(undefined);
    const codingJobs: CodingJobRecord[] = [
      {
        id: "job_run1",
        agent: "claude",
        mode: "edit",
        project_path: "/Users/tony/Projects/Alfred",
        prompt: "Refactor Rex wrapper",
        status: "running",
        cli_session_id: "sess-run-1",
        rex_session_id: null,
        rex_block_id: null,
        output: "Working...",
        error: "",
        exit_code: null,
        created_at: "2026-12-31T05:00:00Z",
        started_at: "2026-12-31T05:00:01Z",
        steps: [], work_copy: null, snapshot: "", tests: null, outcome: "", request: null,
        finished_at: null,
      },
    ];

    useAlfredMock.mockReturnValue(
      makeAlfredState({
        codingJobs,
        refreshCodingJobs,
        cancelCodingJob,
        openCodingJobInRex,
      }),
    );

    render(<HudWindow />);
    await act(async () => {
      await Promise.resolve();
    });

    const jobsBtn = screen.getByRole("button", { name: /Coding Jobs/i });
    expect(jobsBtn).toHaveTextContent("Jobs (1)");
    fireEvent.click(jobsBtn);

    expect(screen.getByRole("dialog", { name: /Coding Jobs/i })).toBeInTheDocument();
    expect(screen.getByText("/Users/tony/Projects/Alfred")).toBeInTheDocument();
    expect(screen.getByText("Refactor Rex wrapper")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Details" }));
    expect(screen.getByText("sess-run-1")).toBeInTheDocument();
    expect(screen.getByText("Working...")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Open in Rex" }));
      await Promise.resolve();
    });
    expect(openCodingJobInRex).toHaveBeenCalledWith("job_run1");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await Promise.resolve();
    });
    expect(cancelCodingJob).toHaveBeenCalledWith("job_run1");

    invokeMock.mockClear();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: /Coding Jobs/i })).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalledWith("set_window_mode", { mode: "orb" });
  });
});
