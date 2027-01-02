import type {
  ActionLogEntry,
  AlfredState,
  ApprovalsResponse,
  ChatResponse,
  CodingJobRecord,
  CodingAnswer,
  CodingJobsResponse,
  CodingProject,
  CodingReview,
  EffortMode,
  MCPServerPatch,
  MCPServerStatus,
  MCPServersResponse,
  MCPServerUpsertPayload,
  MemoryFact,
  MemoryPatch,
  ModelTestResult,
  PermissionKind,
  PermissionsStatus,
  SearchResults,
  SearchFolder,
  ServiceCheck,
  ServiceKind,
  ServiceState,
  SkillInfo,
  SkillReview,
  SessionMessagesResponse,
  SessionSummary,
  SessionsResponse,
  SettingsSnapshot,
  SidecarConnection,
  StatusResponse,
  WebsiteStatus,
  WsEvent,
} from "./types";

export interface AlfredClientHooks {
  handleCaptureVisibility?: boolean;
  onHideForCapture?: () => Promise<void> | void;
  onRestoreAfterCapture?: () => Promise<void> | void;
  onConnectionChange?: (connected: boolean) => void;
}

/** A failed sidecar request, with messages per field when the sidecar rejected some values. */
export class SidecarRequestError extends Error {
  readonly fieldErrors: Record<string, string> | null;

  constructor(message: string, body: string) {
    let detail: unknown = null;
    try {
      detail = (JSON.parse(body) as { detail?: unknown }).detail;
    } catch {
      detail = null;
    }
    // The sidecar's own explanation is written for people, so show it alone.
    super(typeof detail === "string" && detail ? detail : message);
    this.name = "SidecarRequestError";
    this.fieldErrors =
      detail !== null && typeof detail === "object" && !Array.isArray(detail)
        ? (detail as Record<string, string>)
        : null;
  }
}

const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 5000];

/** Return true when running inside a Tauri v2 webview shell. */
export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

/** Typed HTTP + WebSocket client for the bearer-gated Alfred Python sidecar. */
export class AlfredClient {
  private readonly connection: SidecarConnection;
  private readonly hooks: AlfredClientHooks;
  private ws: WebSocket | null = null;
  private onEvent: ((event: WsEvent) => void) | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private reconnectAttempt = 0;
  private manuallyDisconnected = false;

  constructor(connection: SidecarConnection, hooks: AlfredClientHooks = {}) {
    this.connection = connection;
    this.hooks = hooks;
  }

  get hasValidToken(): boolean {
    return this.connection.token.trim().length > 0;
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    if (!this.hasValidToken) {
      throw new Error("Sidecar authentication token is unavailable.");
    }

    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${this.connection.token}`);
    if (init.body !== undefined && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }

    const response = await fetch(`${this.connection.base_url}${path}`, {
      ...init,
      headers,
    });

    if (!response.ok) {
      let detail = "";
      try {
        detail = await response.text();
      } catch {
        detail = "";
      }
      throw new SidecarRequestError(
        `Sidecar request ${init.method ?? "GET"} ${path} failed (${response.status})${
          detail ? `: ${detail}` : ""
        }`,
        detail,
      );
    }

    return (await response.json()) as T;
  }

  getStatus(): Promise<StatusResponse> {
    return this.request<StatusResponse>("/api/status");
  }

  sendChat(
    message: string,
    sessionId?: string | null,
    inputSource: "text" | "voice" = "text",
  ): Promise<ChatResponse> {
    return this.request<ChatResponse>("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        message,
        session_id: sessionId ?? null,
        input_source: inputSource,
      }),
    });
  }

  resolveConfirm(
    requestId: string,
    approved: boolean,
    optionId?: string,
    edits?: Record<string, string>,
  ): Promise<{ request_id: string; approved: boolean; resolved: boolean }> {
    return this.request("/api/confirm", {
      method: "POST",
      body: JSON.stringify({ request_id: requestId, approved, option_id: optionId, edits }),
    });
  }

  getApprovals(): Promise<ApprovalsResponse> {
    return this.request<ApprovalsResponse>("/api/approvals");
  }

  addApprovalRule(toolName: string, effect: "ask" | "deny"): Promise<{ id: number }> {
    return this.request("/api/approvals", {
      method: "POST",
      body: JSON.stringify({ tool_name: toolName, effect }),
    });
  }

  deleteApprovalRule(ruleId: number): Promise<{ deleted: boolean }> {
    return this.request(`/api/approvals/${ruleId}`, { method: "DELETE" });
  }

  emergencyStop(): Promise<{ state: string; cancelled_confirmations: number }> {
    return this.request("/api/stop", { method: "POST" });
  }

  setEffort(mode: EffortMode): Promise<{ effort_mode: EffortMode }> {
    return this.request("/api/config/effort", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
  }

  getSettings(): Promise<SettingsSnapshot> {
    return this.request<SettingsSnapshot>("/api/settings");
  }

  /** Save changed settings; null resets one to its default. */
  updateSettings(settings: Record<string, unknown>): Promise<SettingsSnapshot> {
    return this.request<SettingsSnapshot>("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({ settings }),
    });
  }

  testModel(baseUrl: string, model: string, apiKey: string): Promise<ModelTestResult> {
    return this.request<ModelTestResult>("/api/settings/test-model", {
      method: "POST",
      body: JSON.stringify({ base_url: baseUrl, model, api_key: apiKey }),
    });
  }

  toggleVoice(
    enabled: boolean,
  ): Promise<{ enabled: boolean; voice_state: AlfredState }> {
    return this.request("/api/voice/toggle", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    });
  }

  triggerListen(): Promise<{ state: AlfredState }> {
    return this.request("/api/voice/listen", { method: "POST" });
  }

  setVoiceConfig(config: {
    voice?: string;
    speed?: number;
  }): Promise<{ tts_voice: string; tts_speed: number; tts_engine: string }> {
    return this.request("/api/voice/config", {
      method: "POST",
      body: JSON.stringify(config),
    });
  }

  previewVoice(
    sample: { text?: string; voice?: string; speed?: number } = {},
  ): Promise<{ ok: boolean; tts_voice: string; tts_engine: string }> {
    return this.request("/api/voice/preview", {
      method: "POST",
      body: JSON.stringify(sample),
    });
  }

  ackCapture(): Promise<{ acked: boolean }> {
    return this.request("/api/window/capture-ack", { method: "POST" });
  }

  ackWindowMode(requestId: string): Promise<{ acked: boolean }> {
    return this.request("/api/window/mode-ack", {
      method: "POST",
      body: JSON.stringify({ request_id: requestId }),
    });
  }

  requestPermission(
    permission: PermissionKind,
  ): Promise<{ permissions: PermissionsStatus }> {
    return this.request("/api/permissions/request", {
      method: "POST",
      body: JSON.stringify({ permission }),
    });
  }

  getMemory(): Promise<{ memories: MemoryFact[] }> {
    return this.request("/api/memory");
  }

  getMcpServers(): Promise<MCPServersResponse> {
    return this.request("/api/mcp/servers");
  }

  addMcpServers(
    payload: MCPServerUpsertPayload,
  ): Promise<{ servers: MCPServerStatus[]; added: string[] }> {
    return this.request("/api/mcp/servers", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  reloadMcpServer(name: string): Promise<{ server: MCPServerStatus }> {
    return this.request(`/api/mcp/servers/${encodeURIComponent(name)}/reload`, {
      method: "POST",
    });
  }

  updateMcpServer(
    name: string,
    patch: MCPServerPatch,
  ): Promise<{ server: MCPServerStatus }> {
    return this.request(`/api/mcp/servers/${encodeURIComponent(name)}/update`, {
      method: "POST",
      body: JSON.stringify(patch),
    });
  }

  deleteMcpServer(name: string): Promise<{ deleted: boolean; name: string }> {
    return this.request(`/api/mcp/servers/${encodeURIComponent(name)}`, {
      method: "DELETE",
    });
  }

  getCodingJobs(limit = 30): Promise<CodingJobsResponse> {
    return this.request(
      `/api/coding/jobs?limit=${encodeURIComponent(String(limit))}`,
    );
  }

  cancelCodingJob(jobId: string): Promise<{ job: CodingJobRecord }> {
    return this.request(
      `/api/coding/jobs/${encodeURIComponent(jobId)}/cancel`,
      { method: "POST" },
    );
  }

  getCodingReview(jobId: string): Promise<CodingReview> {
    return this.request(`/api/coding/jobs/${encodeURIComponent(jobId)}/review`);
  }

  changeCodingJob(
    jobId: string,
    action: "check" | "send-back" | "use" | "discard",
    body: Record<string, string> = {},
  ): Promise<{ job: CodingJobRecord }> {
    return this.request(`/api/coding/jobs/${encodeURIComponent(jobId)}/${action}`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  answerCodingAgent(jobId: string, answer: CodingAnswer): Promise<{ answered: boolean }> {
    return this.request(`/api/coding/jobs/${encodeURIComponent(jobId)}/answer`, {
      method: "POST",
      body: JSON.stringify(answer),
    });
  }

  getCodingProjects(): Promise<{ projects: CodingProject[] }> {
    return this.request("/api/coding/projects");
  }

  openCodingJobInRex(jobId: string): Promise<{
    job: CodingJobRecord | null;
    session_id?: string | null;
    block_id?: string | null;
    focused_app?: boolean;
  }> {
    return this.request(
      `/api/coding/jobs/${encodeURIComponent(jobId)}/open`,
      { method: "POST" },
    );
  }

  getWebsite(): Promise<WebsiteStatus> {
    return this.request("/api/website");
  }

  changeWebsite(action: "show" | "close"): Promise<WebsiteStatus> {
    return this.request(`/api/website/${action}`, { method: "POST" });
  }

  getSessions(limit = 50): Promise<SessionsResponse> {
    return this.request(`/api/sessions?limit=${encodeURIComponent(String(limit))}`);
  }

  getSessionMessages(sessionId: string, limit = 200): Promise<SessionMessagesResponse> {
    return this.request(
      `/api/sessions/${encodeURIComponent(sessionId)}/messages?limit=${encodeURIComponent(
        String(limit),
      )}`,
    );
  }

  selectSession(sessionId: string, limit = 200): Promise<SessionMessagesResponse> {
    return this.request(
      `/api/sessions/${encodeURIComponent(sessionId)}/select?limit=${encodeURIComponent(
        String(limit),
      )}`,
      { method: "POST" },
    );
  }

  updateSession(
    sessionId: string,
    patch: { title?: string; pinned?: boolean },
  ): Promise<{ session: SessionSummary }> {
    return this.request(`/api/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    });
  }

  searchHistory(text: string): Promise<SearchResults> {
    return this.request(`/api/search?q=${encodeURIComponent(text)}`);
  }

  openNote(name: string): Promise<{ opened: boolean }> {
    return this.request("/api/notes/open", { method: "POST", body: JSON.stringify({ name }) });
  }

  getSkills(): Promise<{ skills: SkillInfo[] }> {
    return this.request("/api/skills");
  }

  reviewSkill(id: string): Promise<SkillReview> {
    return this.request("/api/skills/review", { method: "POST", body: JSON.stringify({ id }) });
  }

  setSkillOn(id: string, on: boolean, digest = ""): Promise<{ skills: SkillInfo[] }> {
    return this.request("/api/skills", {
      method: "PATCH",
      body: JSON.stringify({ id, on, digest }),
    });
  }

  addSkill(): Promise<{ added: string | null; skills: SkillInfo[] }> {
    return this.request("/api/skills/add", { method: "POST" });
  }

  revealSkill(id: string): Promise<{ opened: boolean }> {
    return this.request("/api/skills/reveal", { method: "POST", body: JSON.stringify({ id }) });
  }

  getServices(): Promise<Record<ServiceKind, ServiceState>> {
    return this.request("/api/services");
  }

  checkService(kind: ServiceKind): Promise<ServiceCheck> {
    return this.request("/api/services/check", { method: "POST", body: JSON.stringify({ kind }) });
  }

  getFolders(): Promise<{ folders: SearchFolder[] }> {
    return this.request("/api/folders");
  }

  addFolder(): Promise<{ folders: SearchFolder[] }> {
    return this.request("/api/folders/add", { method: "POST" });
  }

  removeFolder(path: string): Promise<{ folders: SearchFolder[] }> {
    return this.request("/api/folders/remove", { method: "POST", body: JSON.stringify({ path }) });
  }

  openFile(path: string): Promise<{ opened: boolean }> {
    return this.request("/api/files/open", { method: "POST", body: JSON.stringify({ path }) });
  }

  newSession(): Promise<{ session_id: null }> {
    return this.request("/api/sessions/new", { method: "POST" });
  }

  deleteSession(
    sessionId: string,
  ): Promise<{ deleted: boolean; id: string; active_session_id: string | null }> {
    return this.request(`/api/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    });
  }

  updateMemory(factId: number, patch: MemoryPatch): Promise<{ memory: MemoryFact }> {
    return this.request(`/api/memory/${factId}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    });
  }

  deleteMemory(factId: number): Promise<{ deleted: boolean; id: number }> {
    return this.request(`/api/memory/${factId}`, { method: "DELETE" });
  }

  getLogs(limit = 100): Promise<{ logs: ActionLogEntry[] }> {
    return this.request(`/api/logs?limit=${encodeURIComponent(String(limit))}`);
  }

  /** Open an authenticated WebSocket stream and route incoming sidecar events. */
  connect(onEvent: (event: WsEvent) => void): void {
    this.onEvent = onEvent;
    this.manuallyDisconnected = false;
    this.clearReconnectTimer();

    if (!this.hasValidToken) {
      return;
    }
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const sep = this.connection.ws_url.includes("?") ? "&" : "?";
    const url = `${this.connection.ws_url}${sep}token=${encodeURIComponent(
      this.connection.token,
    )}`;

    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => {
      this.reconnectAttempt = 0;
      this.hooks.onConnectionChange?.(true);
    };

    ws.onmessage = (msg) => {
      try {
        const parsed = JSON.parse(String(msg.data)) as WsEvent;
        if (!parsed || typeof parsed.type !== "string") {
          return;
        }
        const shouldHandleCapture = this.hooks.handleCaptureVisibility ?? true;
        if (shouldHandleCapture && parsed.type === "hide_for_capture") {
          void this.handleHideForCapture();
        } else if (shouldHandleCapture && parsed.type === "restore_after_capture") {
          void this.handleRestoreAfterCapture();
        }
        this.onEvent?.(parsed);
      } catch {
        // Ignore malformed frames rather than tearing down the event loop.
      }
    };

    ws.onclose = () => {
      if (this.ws === ws) {
        this.ws = null;
      }
      this.hooks.onConnectionChange?.(false);
      if (!this.manuallyDisconnected) {
        this.scheduleReconnect();
      }
    };

    ws.onerror = () => {
      // onclose handles state transition and reconnect scheduling.
    };
  }

  disconnect(): void {
    this.manuallyDisconnected = true;
    this.clearReconnectTimer();
    this.onEvent = null;
    if (this.ws) {
      this.ws.onopen = null;
      this.ws.onmessage = null;
      this.ws.onclose = null;
      this.ws.onerror = null;
      this.ws.close();
      this.ws = null;
    }
    this.hooks.onConnectionChange?.(false);
  }

  private async handleHideForCapture(): Promise<void> {
    try {
      await this.hooks.onHideForCapture?.();
    } catch {
      // Always ack so the sidecar capture gate never stalls for its full timeout.
    } finally {
      try {
        await this.ackCapture();
      } catch {
        // Best-effort ack if sidecar disconnected mid-capture.
      }
    }
  }

  private async handleRestoreAfterCapture(): Promise<void> {
    try {
      await this.hooks.onRestoreAfterCapture?.();
    } catch {
      // Ignore transient window restoration errors.
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.manuallyDisconnected || !this.onEvent || !this.hasValidToken) {
      return;
    }
    const idx = Math.min(this.reconnectAttempt, RECONNECT_DELAYS_MS.length - 1);
    const delay = RECONNECT_DELAYS_MS[idx];
    this.reconnectAttempt += 1;
    this.clearReconnectTimer();
    this.reconnectTimer = setTimeout(() => {
      if (!this.manuallyDisconnected && this.onEvent) {
        this.connect(this.onEvent);
      }
    }, delay);
  }
}
