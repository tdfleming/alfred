export type AlfredState =
  | "idle"
  | "listening"
  | "thinking"
  | "speaking"
  | "awaiting_confirmation"
  | "stopped"
  | "offline";

export type EffortMode = "auto" | "low" | "high" | "xhigh";

export type PermissionKind = "microphone" | "accessibility" | "screen_recording";

export interface SidecarConnection {
  base_url: string;
  ws_url: string;
  token: string;
}

export interface TelemetrySnapshot {
  cpu_percent: number;
  ram_used_gb: number;
  ram_total_gb: number;
  battery_percent: number | null;
}

export interface LLMStatus {
  online: boolean;
  model: string;
  /** Null when the server doesn't say. */
  vision: boolean | null;
  reasoning_efforts: string[];
  problem?: "unreachable" | "key_rejected" | "bad_response" | "model_not_found" | null;
  error: string | null;
}

export interface PermissionsStatus {
  microphone: boolean;
  accessibility: boolean;
  screen_recording: boolean;
  all_granted: boolean;
  instructions: string[];
}

export interface VoiceOption {
  id: string;
  label: string;
}

/** One setting as reported by GET /api/settings. */
export interface SettingEntry {
  value: unknown;
  default: unknown;
  source: "default" | "user" | "environment";
  applies: "now" | "next_use" | "next_turn" | "restart";
}

export interface SettingsSnapshot {
  settings: Record<string, SettingEntry>;
  restart_required: string[];
  problems: Record<string, string>;
}

export interface ModelTestResult {
  ok: boolean;
  message: string;
}

export interface StatusResponse {
  llm: LLMStatus;
  permissions: PermissionsStatus;
  effort_mode: EffortMode;
  voice_state: AlfredState;
  voice_enabled: boolean;
  aec_active: boolean;
  tts_voice?: string;
  tts_speed?: number;
  tts_engine?: "kokoro" | "say" | string;
  available_voices?: VoiceOption[];
  /** How sound is judged: "failed" means the speech model can't run, so loudness is used. */
  speech_detection?: "speech" | "loudness" | "failed" | null;
}

export type HotkeyAction = "listen" | "stop";

/** Keys as macOS writes them, such as ⌃⌥Q. */
export interface Hotkeys {
  listen: string | null;
  stop: string;
  problem: string | null;
}

export interface HotkeyTrialResult {
  action: HotkeyAction;
  problem: string | null;
}

export interface HotkeyControls {
  hotkeys: Hotkeys;
  /** New keys chosen for this, waiting to be pressed once more. */
  trying: HotkeyAction | null;
  result: HotkeyTrialResult | null;
  tryKeys: (action: HotkeyAction, keys: string) => Promise<void>;
  cancel: () => Promise<void>;
  turnOffListen: () => Promise<void>;
}

/** A longer-lasting approval offered with a request, such as for this chat. */
export interface ConfirmOption {
  id: string;
  label: string;
}

export interface ConfirmRequest {
  request_id: string;
  tool_name: string;
  summary: string;
  args_redacted: Record<string, unknown>;
  destructive: boolean;
  expires_at: number;
  options?: ConfirmOption[];
  /** A risk to show with the request. */
  note?: string;
  /** The details must be read in full, so the small popover should not offer approval. */
  needs_review?: boolean;
  /** What a tool is about to send, exactly as it will be sent. */
  message?: OutgoingMessage | null;
}

export interface MessageField {
  key: string;
  label: string;
  kind: "recipients" | "line" | "text" | "other";
  /** A list of recipients has one on each line. */
  value: string;
  editable: boolean;
  /** If given, the value must be one of these. */
  options?: string[];
}

export interface OutgoingMessage {
  kind: "send" | "draft" | "event" | "form";
  /** The card's question, such as "Send this?". */
  title: string;
  /** What approving does, such as "Send". */
  button: string;
  headline: string;
  fields: MessageField[];
  warnings: string[];
}

export interface ApprovalRule {
  id: number;
  effect: "allow" | "ask" | "deny";
  tool_name: string;
  label: string;
  last_used_at: string | null;
  use_count: number;
}

export interface ApprovalsResponse {
  rules: ApprovalRule[];
  tools: string[];
}

export interface ConfirmResolvedPayload {
  request_id: string;
  approved: boolean;
  source: string;
}

export interface ChatResponse {
  reply: string;
  /** Null if the user only asked for a new chat. */
  session_id: string | null;
  cancelled: boolean;
}

export interface MemoryFact {
  id: number;
  content: string;
  created_at: string;
  /** The chat it was saved in. The title is null if that chat was deleted. */
  session_id?: string | null;
  session_title?: string | null;
  /** Never in the prompt; Alfred finds it only by searching. */
  private?: boolean;
  pinned?: boolean;
  /** Whether it is in every prompt now. */
  loaded?: boolean;
}

export type MemoryPatch = Partial<Pick<MemoryFact, "content" | "private" | "pinned">>;

export interface SessionSummary {
  id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
  message_count: number;
  pinned?: boolean;
}

export interface SkillInfo {
  id: string;
  name: string;
  description: string;
  source: "alfred" | "agents" | "claude" | "built-in";
  on: boolean;
  /** Why it can't be used, or "". */
  problem: string;
  /** Files that changed since it was turned on, which turned it off. */
  changed: string[];
  /** Another skill with the same name is used instead. */
  hidden: boolean;
}

export interface SkillReview {
  id: string;
  instructions: string;
  files: string[];
  folder: string;
  /** Identifies exactly what was shown, so nothing else can be turned on. */
  digest: string;
  too_long: boolean;
}

export interface SkillActions {
  refresh: () => Promise<void>;
  review: (id: string) => Promise<SkillReview>;
  setOn: (id: string, on: boolean, digest?: string) => Promise<void>;
  /** Opens the Mac's folder chooser. Returns the new skill's ID, or null if cancelled. */
  add: () => Promise<string | null>;
  reveal: (id: string) => Promise<void>;
}

export interface SearchMatch {
  /** A chat's ID, a memory's ID, or a note's file name. */
  id: string;
  title: string;
  date: string;
  /** Matching words are between \u0002 and \u0003. */
  snippet: string;
}

export interface SearchResults {
  chats: SearchMatch[];
  memories: SearchMatch[];
  notes: SearchMatch[];
}

/** Things the Chats and Memory tabs can do besides opening and deleting. */
export interface HistoryActions {
  search: (text: string) => Promise<SearchResults>;
  updateChat: (sessionId: string, patch: { title?: string; pinned?: boolean }) => Promise<void>;
  openNote: (name: string) => Promise<void>;
  updateMemory: (factId: number, patch: MemoryPatch) => Promise<void>;
}

/** What is used for mail or calendar, and what else can be chosen. */
export interface ServiceState {
  using: string;
  label: string;
  connected: boolean;
  options: { value: string; label: string }[];
}

export type ServiceKind = "mail" | "calendar";

export interface ServiceCheck {
  ok: boolean;
  message: string;
  calendars?: { id: string; name: string; account: string }[];
}

export interface ServiceActions {
  load: () => Promise<Record<ServiceKind, ServiceState>>;
  /** Tries Apple's app. The first time, macOS asks for access. */
  check: (kind: ServiceKind) => Promise<ServiceCheck>;
}

/** A folder Alfred may search. */
export interface SearchFolder {
  path: string;
  /** Why it can't be searched, or "". */
  problem: string;
}

export interface FolderActions {
  list: () => Promise<SearchFolder[]>;
  /** Opens the Mac's folder chooser. */
  add: () => Promise<SearchFolder[]>;
  remove: (path: string) => Promise<SearchFolder[]>;
}

/** A web page Alfred opened, or one of the user's files he read, for a reply. */
export type PageSource = { title: string } & (
  | { url: string; path?: undefined }
  | { path: string; url?: undefined }
);

export interface StoredMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
  sources?: PageSource[];
  steps?: ChatStep[];
}

export interface SessionsResponse {
  sessions: SessionSummary[];
  active_session_id: string | null;
}

export interface SessionMessagesResponse {
  session_id: string;
  messages: StoredMessage[];
}

export type MCPSafetyMode = "smart" | "confirm" | "safe";

/** Settings that can be changed on a configured MCP server. */
export interface MCPServerPatch {
  enabled?: boolean;
  safety?: MCPSafetyMode;
  public_web?: boolean;
}

export interface MCPToolSummary {
  name: string;
  registered_name: string;
  description: string;
  safety_tier: "safe" | "confirm" | "blocked" | string;
  destructive: boolean;
}

export interface MCPServerStatus {
  name: string;
  command: string;
  args_redacted: string[];
  env_keys: string[];
  enabled: boolean;
  safety: MCPSafetyMode;
  public_web: boolean;
  connected: boolean;
  error: string | null;
  tools: MCPToolSummary[];
}

export interface MCPServersResponse {
  servers: MCPServerStatus[];
}

export interface MCPServerUpsertPayload {
  raw_json?: string;
  name?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  enabled?: boolean;
  safety?: MCPSafetyMode;
}

export type CodingJobStatus =
  | "queued"
  | "running"
  | "completed"
  | "failed"
  | "cancelled"
  | "timed_out"
  | string;

export interface CodingJobRecord {
  id: string;
  agent: "agy" | "claude" | string;
  mode: "plan" | "edit" | string;
  project_path: string;
  prompt: string;
  status: CodingJobStatus;
  cli_session_id: string | null;
  rex_session_id: string | null;
  rex_block_id: string | null;
  output: string;
  error: string;
  exit_code: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  /** What it is doing or has done, newest last. */
  steps: string[];
  /** The separate copy it works in, while there is one. */
  work_copy: { folder: string; branch: string } | null;
  snapshot: string;
  tests: CodingTests | null;
  outcome: "" | "used" | "discarded";
  /** What the agent is waiting for. */
  request: CodingRequest | null;
}

/** Something only the user can answer. */
export interface CodingRequest {
  id: string;
  kind: "permission" | "question";
  title: string;
  /** Exactly what would be done. */
  detail: string;
  folder: string;
  reason: string;
  warnings: string[];
  questions: {
    key: string;
    text: string;
    choices: { value: string; label: string; description: string }[];
    several: boolean;
    free: boolean;
  }[];
  expires_at: number;
}

export interface CodingAnswer {
  request_id: string;
  allow: boolean;
  for_job?: boolean;
  answers?: Record<string, string[]>;
}

export interface CodingTests {
  command: string;
  passed: boolean;
  output: string;
}

/** What a finished job changed, as read from git. */
export interface CodingReview {
  snapshot: string;
  files: { path: string; change: string; added: number | null; removed: number | null }[];
  diff: string;
  diff_cut: boolean;
  warnings: string[];
  tests: CodingTests | null;
  test_command: string;
  bytes: number;
}

/** What the user can do with a finished job. All throw on failure. */
export interface CodingActions {
  review: (jobId: string) => Promise<CodingReview>;
  checkAgain: (jobId: string) => Promise<void>;
  sendBack: (jobId: string, prompt: string) => Promise<void>;
  use: (jobId: string, snapshot: string) => Promise<void>;
  discard: (jobId: string) => Promise<void>;
  answer: (jobId: string, answer: CodingAnswer) => Promise<void>;
  projects: () => Promise<CodingProject[]>;
}

export interface CodingProject {
  path: string;
  name: string;
  suggested: { setup: string; test: string };
}

export interface CodingProjectSettings {
  agent?: "agy" | "claude";
  setup?: string;
  test?: string;
  minutes?: number;
}

export interface CodingJobsResponse {
  jobs: CodingJobRecord[];
  active_project: string | null;
}

export interface ActionLogEntry {
  id: number | null;
  timestamp: string;
  tool_name: string;
  safety_tier: string;
  decision: string;
  status: string;
  duration_ms: number;
  args_redacted: Record<string, unknown>;
  summary: string;
}

export interface ToolCallEvent {
  id: string;
  name: string;
  arguments_json: string;
  /** What the call is about to do. */
  summary: string;
  session_id: string | null;
}

/** One tool call behind a reply. Those saved before 0.24.0 have no summary or approval. */
export interface ChatStep {
  id: string;
  name: string;
  summary: string;
  /** "ok", "running" or why it was not done. */
  status: string;
  /** Who decided: "user", "user_changed", "rule", "chat", "changed", or "" if nobody had to. */
  approval: string;
  duration_ms: number | null;
  arguments: Record<string, unknown>;
  result: string;
  /** Whether the result was saved. */
  kept: boolean;
}

/** Whether the sidecar process is running, as reported by the desktop shell. */
export interface SidecarStatus {
  phase: "starting" | "ready" | "restarting" | "failed";
  message: string | null;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  streaming?: boolean;
  cancelled?: boolean;
  steps?: ChatStep[];
  sources?: PageSource[];
  createdAt: string;
}

export type WsEvent =
  | { type: "state_changed"; payload: { state: AlfredState; previous?: AlfredState } }
  | { type: "audio_level"; payload: { level: number; state: AlfredState } }
  | { type: "transcript"; payload: { text: string; command_text?: string; source?: string } }
  | { type: "token_delta"; payload: { delta: string; session_id: string | null } }
  | { type: "draft_discarded"; payload: { session_id: string | null } }
  | {
      type: "turn_complete";
      payload: { reply: string; session_id: string | null; cancelled: boolean; sources?: PageSource[] };
    }
  | { type: "tool_call"; payload: ToolCallEvent }
  | { type: "tool_result"; payload: { step: ChatStep; session_id: string | null } }
  | { type: "confirm_request"; payload: ConfirmRequest }
  | { type: "confirm_resolved"; payload: ConfirmResolvedPayload }
  | { type: "hide_for_capture"; payload: Record<string, never> }
  | { type: "restore_after_capture"; payload: Record<string, never> }
  | {
      type: "set_window_mode";
      payload: { mode: "orb" | "hud"; request_id?: string };
    }
  | { type: "llm_status"; payload: LLMStatus }
  | { type: "session_changed"; payload: { session_id: string | null } }
  /** The user asked for a new chat, perhaps with something to do there. */
  | { type: "new_chat"; payload: { session_id: string | null; request: string } }
  | {
      type: "coding_job_updated";
      payload: { job: CodingJobRecord; active_project: string | null };
    }
  | { type: "website_changed"; payload: WebsiteStatus }
  | { type: "settings_updated"; payload: { changed: string[] } }
  | { type: "error"; payload: { source: string; message: string } };

/** The browser window Alfred uses for websites. */
export interface WebsiteStatus {
  open: boolean;
  site: string;
  /** Whether the user typed something private there, so that Alfred no longer uses it. */
  yours: boolean;
}

/** Update progress reported by the desktop shell. */
export interface UpdateStatus {
  current_version: string;
  supported: boolean;
  phase: "idle" | "checking" | "up_to_date" | "available" | "installing";
  version: string | null;
  notes: string | null;
  error: string | null;
}
