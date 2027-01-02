import { useCallback, useEffect, useState } from "react";
import { SidecarRequestError } from "../lib/client";
import type {
  MCPServerStatus,
  ModelTestResult,
  SettingEntry,
  SettingsSnapshot,
  FolderActions,
  CodingProject,
  CodingProjectSettings,
  ServiceActions,
  HotkeyControls,
  ServiceKind,
  ServiceState,
  SkillActions,
  SkillInfo,
  UpdateStatus,
  VoiceOption,
} from "../lib/types";
import { ApprovalsSection, type ApprovalActions } from "./ApprovalsSection";
import { CodingProjectsSection } from "./CodingProjectsSection";
import { ServicesSection } from "./ServicesSection";
import { FoldersSection } from "./FoldersSection";
import { HotkeysSection } from "./HotkeysSection";
import { SkillsSection } from "./SkillsSection";
import { BUTTON_CLASS, INPUT_CLASS } from "./settingsStyles";

export interface SettingsModalProps {
  /** Changes whenever settings were saved anywhere, so the modal reloads. */
  revision: number;
  availableVoices: VoiceOption[];
  ttsEngine: string;
  speechDetectionFailed: boolean;
  hotkeys: HotkeyControls;
  mcpServers: MCPServerStatus[];
  updateStatus: UpdateStatus | null;
  approvals: ApprovalActions;
  skills: SkillInfo[];
  skillActions: SkillActions;
  folderActions: FolderActions;
  serviceActions: ServiceActions;
  onLoadProjects: () => Promise<CodingProject[]>;
  /** True while another dialog is open on top, which then owns the Escape key. */
  covered: boolean;
  onLoad: () => Promise<SettingsSnapshot>;
  onSave: (changes: Record<string, unknown>) => Promise<SettingsSnapshot>;
  onTestModel: (baseUrl: string, model: string, apiKey: string) => Promise<ModelTestResult>;
  onPreviewVoice: (sample: { voice?: string; speed?: number }) => Promise<void>;
  onOpenMcp: () => void;
  onOpenUpdates: () => void;
  onClose: () => void;
}

interface Field {
  /** Takes its choices from what is connected. */
  service?: ServiceKind;
  key: string;
  label: string;
  help?: string;
  kind: "text" | "secret" | "long_text" | "number" | "choice" | "lines" | "added_lines";
  step?: number;
  options?: { value: string; label: string }[];
}

interface Section {
  id: string;
  label: string;
  fields: Field[];
}

const EFFORT_CHOICES = [
  { value: "auto", label: "Auto" },
  { value: "low", label: "Low (fastest)" },
  { value: "high", label: "High" },
  { value: "xhigh", label: "Extra high (slowest)" },
];

const VISION_CHOICES = [
  { value: "auto", label: "Auto" },
  { value: "supported", label: "Can read images" },
  { value: "unsupported", label: "Text only" },
];

const SECTIONS: Section[] = [
  {
    id: "general",
    label: "General",
    fields: [
      {
        key: "persona",
        label: "Personality",
        help: "How Alfred should behave and speak.",
        kind: "long_text",
      },
      {
        key: "safety.confirm_timeout_seconds",
        label: "Approval time limit (seconds)",
        help: "How long Alfred waits for you to approve an action before cancelling it.",
        kind: "number",
        step: 5,
      },
    ],
  },
  {
    id: "model",
    label: "Model",
    fields: [
      {
        key: "llm.base_url",
        label: "Server address",
        help: "Any OpenAI-compatible server. If it is not on this Mac, your chats are sent to it.",
        kind: "text",
      },
      { key: "llm.model", label: "Model name", kind: "text" },
      {
        key: "llm.api_key",
        label: "API key",
        help: "Only if the server requires one. Cleared when you switch to another server.",
        kind: "secret",
      },
      {
        key: "effort_mode",
        label: "Reasoning effort",
        help: "Auto uses more effort for longer or harder requests.",
        kind: "choice",
        options: EFFORT_CHOICES,
      },
      {
        key: "llm.vision",
        label: "Image support",
        help: "Auto uses what the server reports. Change it if that is wrong or missing.",
        kind: "choice",
        options: VISION_CHOICES,
      },
      {
        key: "llm.context_length",
        label: "Context size (tokens)",
        help: "How much the model can read at once. 0 uses what the server reports.",
        kind: "number",
        step: 1024,
      },
    ],
  },
  {
    id: "search",
    label: "Search",
    fields: [
      {
        key: "search.service",
        label: "Web search",
        help: "With Firecrawl, Alfred can read the results and answer from them. No account is needed for a limited number of searches a day.",
        kind: "choice",
        options: [
          { value: "firecrawl", label: "Firecrawl" },
          { value: "browser", label: "Only open my browser" },
        ],
      },
      {
        key: "search.api_key",
        label: "Firecrawl API key",
        help: "Optional. A key from firecrawl.dev raises the limits.",
        kind: "secret",
      },
      {
        key: "search.page_scripts",
        label: "Pages that are empty without their scripts",
        help: "Sites such as Reddit and YouTube. Alfred loads them out of sight with macOS's WebKit, signed in to nothing. Their scripts also contact other companies, such as advertisers.",
        kind: "choice",
        options: [
          { value: "webkit", label: "Load them" },
          { value: "off", label: "Don't load them" },
        ],
      },
    ],
  },
  {
    id: "services",
    label: "Mail & Calendar",
    fields: [
      {
        key: "services.mail",
        label: "Mail",
        help: "Apple Mail, or any connected MCP server that handles email. Alfred never switches to another by himself while one is chosen.",
        kind: "choice",
        service: "mail",
      },
      {
        key: "services.calendar",
        label: "Calendar",
        help: "Apple Calendar includes the iCloud, Google and Exchange accounts on this Mac.",
        kind: "choice",
        service: "calendar",
      },
    ],
  },
  {
    id: "voice",
    label: "Voice",
    fields: [
      { key: "voice.tts_voice", label: "Voice", kind: "choice" },
      {
        key: "voice.tts_speed",
        label: "Speaking speed",
        help: "1 is normal. Use 0.75 to 1.4.",
        kind: "number",
        step: 0.05,
      },
      { key: "voice.wake_word", label: "Wake word", kind: "text" },
      {
        key: "voice.aliases",
        label: "Other spellings",
        help: "Ways the wake word may be misheard. One per line.",
        kind: "lines",
      },
      {
        key: "voice.wake_sensitivity",
        label: "Wake word sensitivity",
        help: "How closely what you say must match. Other spellings always count.",
        kind: "choice",
        options: [
          { value: "strict", label: "Strict: exactly his name" },
          { value: "normal", label: "Normal: one letter may differ" },
          { value: "relaxed", label: "Relaxed: two letters may differ" },
        ],
      },
      {
        key: "voice.listen_for",
        label: "Listen for",
        help: "Alfred can ignore typing, doors and other noises. He can't tell you from someone on TV.",
        kind: "choice",
        options: [
          { value: "speech", label: "Speech only" },
          { value: "loudness", label: "Any loud sound" },
        ],
      },
      {
        key: "voice.followup_seconds",
        label: "Follow-up time (seconds)",
        help: "How long Alfred keeps listening after a reply.",
        kind: "number",
        step: 1,
      },
      { key: "voice.stt_model", label: "Speech recognition model", kind: "text" },
    ],
  },
  { id: "hotkeys", label: "Hotkeys", fields: [] },
  {
    id: "safety",
    label: "Safety",
    fields: [
      {
        key: "safety.denied_path_patterns",
        label: "Protected files and folders",
        help: "Alfred's file tools can never open these. One per line, for example ~/Private/*",
        kind: "added_lines",
      },
      {
        key: "safety.blocked_shell_patterns",
        label: "Blocked commands",
        help: "Commands matching these patterns never run. One regular expression per line.",
        kind: "added_lines",
      },
    ],
  },
  {
    id: "coding",
    label: "Coding",
    fields: [
      {
        key: "coding.default_agent",
        label: "Default agent",
        kind: "choice",
        options: [
          { value: "agy", label: "agy" },
          { value: "claude", label: "claude" },
        ],
      },
      { key: "coding.projects_root", label: "Projects folder", kind: "text" },
      {
        key: "coding.job_timeout_seconds",
        label: "Job time limit (seconds)",
        kind: "number",
        step: 60,
      },
      {
        key: "coding.inline_wait_seconds",
        label: "Wait before moving a question to the background (seconds)",
        kind: "number",
        step: 1,
      },
      {
        key: "coding.agy_binary",
        label: "agy location",
        help: "Leave empty to find it automatically.",
        kind: "text",
      },
      {
        key: "coding.claude_binary",
        label: "claude location",
        help: "Leave empty to find it automatically.",
        kind: "text",
      },
      {
        key: "coding.rex_binary",
        label: "Rex location",
        help: "Leave empty to find it automatically.",
        kind: "text",
      },
    ],
  },
  { id: "skills", label: "Skills", fields: [] },
  { id: "folders", label: "Folders", fields: [] },
  { id: "approvals", label: "Approvals", fields: [] },
  { id: "privacy", label: "Privacy", fields: [] },
  { id: "about", label: "About", fields: [] },
];

const ALL_FIELDS = SECTIONS.flatMap((section) => section.fields);

const PRIMARY_BUTTON_CLASS =
  "rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50";

function toLines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

/** Text shown in the editor for a stored value. */
function toDraft(field: Field, entry: SettingEntry, value: unknown): string {
  if (field.kind === "added_lines") {
    const builtIn = entry.default as string[];
    return (value as string[]).filter((item) => !builtIn.includes(item)).join("\n");
  }
  return Array.isArray(value) ? value.join("\n") : String(value);
}

/** Value to save for edited text; throws a readable message if it cannot be used. */
function fromDraft(field: Field, entry: SettingEntry, draft: string): unknown {
  switch (field.kind) {
    case "number": {
      const parsed = Number(draft);
      if (!draft.trim() || !Number.isFinite(parsed)) {
        throw new Error("Enter a number.");
      }
      return parsed;
    }
    case "lines":
      return toLines(draft);
    case "added_lines":
      return [...(entry.default as string[]), ...toLines(draft)];
    default:
      return draft;
  }
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** Host of a model server elsewhere, or null if it is on this Mac. */
function remoteHost(url: string): string | null {
  try {
    const { hostname, host } = new URL(url);
    return ["127.0.0.1", "localhost", "[::1]"].includes(hostname) ? null : host;
  } catch {
    return url;
  }
}

function PrivacySection({
  modelUrl,
  searchService,
  pageScripts,
  servers,
  onOpenMcp,
}: {
  modelUrl: string;
  searchService: string;
  pageScripts: string;
  servers: MCPServerStatus[];
  onOpenMcp: () => void;
}) {
  const modelHost = remoteHost(modelUrl);
  const enabled = servers.filter((server) => server.enabled).map((server) => server.name);
  return (
    <div className="space-y-4 text-xs leading-relaxed text-slate-300">
      <div>
        <h4 className="font-semibold text-slate-100">Stays on this Mac</h4>
        <p className="mt-1">
          {modelHost === null
            ? "Your chats with the model, microphone audio, screenshots, memories, notes and activity log."
            : "Microphone audio, and the stored copies of your chats, memories, notes and activity log."}{" "}
          Alfred keeps its data in{" "}
          <code className="text-sky-300">~/.alfred</code>.
        </p>
      </div>
      <div>
        <h4 className="font-semibold text-slate-100">Can leave this Mac</h4>
        <ul className="mt-1 list-disc space-y-1 pl-4">
          {modelHost !== null && (
            <li>
              <strong>The model server</strong> at <code className="text-sky-300">{modelHost}</code>{" "}
              receives your messages and everything Alfred gives the model to work with, including
              memories, screenshots, and the contents of apps, files and emails it reads or searches.
            </li>
          )}
          <li>
            <strong>Web pages</strong> Alfred reads are fetched straight from their sites, without
            cookies or signing in. Each site sees your internet address and the page requested.
            {pageScripts !== "off" &&
              " If a page is empty without its scripts, they are run, and the other companies they contact see your internet address too."}
          </li>
          <li>
            <strong>Websites</strong> Alfred uses open in his own window, without your cookies or
            accounts. The sites, and the companies they work with, see your internet address. What
            you approve on a form is sent to the site.
          </li>
          <li>
            <strong>Web searches</strong>{" "}
            {searchService === "browser"
              ? "open in your browser, using DuckDuckGo."
              : "go to Firecrawl, which sees what is searched for and your internet address. Searches you ask to see in your browser go to DuckDuckGo."}
          </li>
          <li>
            <strong>Email you approve</strong> is sent by your mail app or server. Your mail and
            calendar are read on this Mac, or by the MCP server you chose.
          </li>
          <li>
            <strong>Links</strong> you ask for open in your browser.
          </li>
          <li>
            <strong>Coding agents</strong> may send project files and your request to their cloud
            services. Alfred asks first, unless you have allowed that agent for the project.
          </li>
          <li>
            <strong>MCP servers</strong> receive whatever Alfred passes to their tools, and may send
            it online.{" "}
            {enabled.length > 0 ? `Enabled now: ${enabled.join(", ")}.` : "None are enabled."}
          </li>
          <li>
            <strong>Speech models</strong> are downloaded from Hugging Face, which may be contacted
            when one loads. Your audio is not sent.
          </li>
          <li>
            <strong>Update checks</strong> contact GitHub daily, without signing in.
          </li>
        </ul>
      </div>
      <button type="button" onClick={onOpenMcp} className={BUTTON_CLASS}>
        Manage MCP servers
      </button>
    </div>
  );
}

/** Modal for viewing and changing Alfred's saved settings. */
export function SettingsModal({
  revision,
  availableVoices,
  ttsEngine,
  speechDetectionFailed,
  hotkeys,
  mcpServers,
  updateStatus,
  approvals,
  skills,
  skillActions,
  folderActions,
  serviceActions,
  onLoadProjects,
  covered,
  onLoad,
  onSave,
  onTestModel,
  onPreviewVoice,
  onOpenMcp,
  onOpenUpdates,
  onClose,
}: SettingsModalProps) {
  const [snapshot, setSnapshot] = useState<SettingsSnapshot | null>(null);
  const [sectionId, setSectionId] = useState(SECTIONS[0].id);
  // Only edited fields are here, so a change saved elsewhere never overwrites an edit.
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [services, setServices] = useState<Record<ServiceKind, ServiceState> | null>(null);
  const [modelTest, setModelTest] = useState<ModelTestResult | "running" | null>(null);

  useEffect(() => {
    let active = true;
    onLoad()
      .then((next) => active && setSnapshot(next))
      .catch((err) => active && setFailure(errorMessage(err)));
    return () => {
      active = false;
    };
  }, [onLoad, revision]);

  useEffect(() => {
    let active = true;
    serviceActions
      .load()
      .then((next) => active && setServices(next))
      .catch(() => {}); // The choices still show what is saved.
    return () => {
      active = false;
    };
  }, [serviceActions, snapshot]);

  const draftOf = (field: Field): string => {
    const entry = snapshot?.settings[field.key];
    return drafts[field.key] ?? (entry ? toDraft(field, entry, entry.value) : "");
  };
  const edited = ALL_FIELDS.filter((field) => {
    const entry = snapshot?.settings[field.key];
    return (
      entry !== undefined &&
      drafts[field.key] !== undefined &&
      drafts[field.key] !== toDraft(field, entry, entry.value)
    );
  });
  const dirty = edited.length > 0;

  const edit = (key: string, value: string) => {
    setDrafts((prev) => ({ ...prev, [key]: value }));
    setErrors(({ [key]: _removed, ...rest }) => rest);
    setSaved(false);
    setConfirmDiscard(false);
    if (key.startsWith("llm.")) {
      setModelTest(null);
    }
  };

  const requestClose = useCallback(() => {
    if (dirty) {
      setConfirmDiscard(true);
    } else {
      onClose();
    }
  }, [dirty, onClose]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !covered) {
        requestClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [covered, requestClose]);

  const showErrors = (next: Record<string, string>) => {
    setErrors(next);
    const inCurrent = SECTIONS.find((item) => item.id === sectionId)?.fields.some(
      (field) => next[field.key],
    );
    const firstBad = SECTIONS.find((item) => item.fields.some((field) => next[field.key]));
    if (!inCurrent && firstBad) {
      setSectionId(firstBad.id);
    }
  };

  const save = async () => {
    if (!snapshot) {
      return;
    }
    const changes: Record<string, unknown> = {};
    const invalid: Record<string, string> = {};
    for (const field of edited) {
      try {
        changes[field.key] = fromDraft(field, snapshot.settings[field.key], drafts[field.key]);
      } catch (err) {
        invalid[field.key] = errorMessage(err);
      }
    }
    setFailure(null);
    if (Object.keys(invalid).length > 0) {
      showErrors(invalid);
      return;
    }
    setSaving(true);
    try {
      setSnapshot(await onSave(changes));
      setDrafts({});
      setErrors({});
      setSaved(true);
    } catch (err) {
      if (err instanceof SidecarRequestError && err.fieldErrors) {
        showErrors(err.fieldErrors);
      } else {
        setFailure(errorMessage(err));
      }
    } finally {
      setSaving(false);
    }
  };

  const draftFor = (key: string) => draftOf(ALL_FIELDS.find((field) => field.key === key)!);

  const previewVoice = async () => {
    const speed = Number(draftFor("voice.tts_speed"));
    setPreviewError(null);
    if (!(speed >= 0.75 && speed <= 1.4)) {
      setPreviewError("Choose a speed from 0.75 to 1.4 first.");
      return;
    }
    setPreviewing(true);
    try {
      await onPreviewVoice({ voice: draftFor("voice.tts_voice"), speed });
    } catch {
      setPreviewError("The voice could not be played. Check that voice is turned on in the HUD.");
    } finally {
      setPreviewing(false);
    }
  };

  const testModel = async () => {
    const url = draftFor("llm.base_url");
    const model = draftFor("llm.model");
    const apiKey = draftFor("llm.api_key");
    setModelTest("running");
    try {
      setModelTest(await onTestModel(url, model, apiKey));
    } catch (err) {
      const reason =
        err instanceof SidecarRequestError && err.fieldErrors
          ? Object.entries(err.fieldErrors)
              .map(([key, message]) => {
                const field = ALL_FIELDS.find((item) => item.key === key);
                return `${field?.label ?? key} ${message}.`;
              })
              .join(" ")
          : errorMessage(err);
      setModelTest({ ok: false, message: reason });
    }
  };

  const renderInput = (field: Field, entry: SettingEntry) => {
    const id = `setting-${field.key}`;
    const shared = {
      id,
      value: draftOf(field),
      disabled: entry.source === "environment" || saving,
      "aria-invalid": errors[field.key] !== undefined,
      className: INPUT_CLASS,
    };
    if (field.kind === "choice") {
      let options =
        field.options ??
        (field.service && (services?.[field.service].options ?? [])) ??
        availableVoices.map((voice) => ({ value: voice.id, label: voice.label }));
      if (!options.some((option) => option.value === shared.value)) {
        options = [{ value: shared.value, label: shared.value }, ...options];
      }
      return (
        <select {...shared} onChange={(event) => edit(field.key, event.target.value)}>
          {options.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      );
    }
    if (field.kind === "long_text" || field.kind === "lines" || field.kind === "added_lines") {
      return (
        <textarea
          {...shared}
          rows={field.kind === "long_text" ? 8 : 3}
          spellCheck={field.kind === "long_text"}
          onChange={(event) => edit(field.key, event.target.value)}
        />
      );
    }
    return (
      <input
        {...shared}
        type={{ number: "number", secret: "password" }[field.kind as string] ?? "text"}
        // A saved secret is shown masked, so typing should replace it rather than add to it.
        onFocus={field.kind === "secret" ? (event) => event.target.select() : undefined}
        step={field.step}
        spellCheck={false}
        autoComplete="off"
        onChange={(event) => edit(field.key, event.target.value)}
      />
    );
  };

  const renderField = (field: Field) => {
    const entry = snapshot?.settings[field.key];
    if (!entry) {
      return null;
    }
    const defaultDraft = toDraft(field, entry, entry.default);
    const canReset = entry.source !== "environment" && draftOf(field) !== defaultDraft;
    const builtIn = field.kind === "added_lines" ? (entry.default as string[]) : [];
    return (
      <div key={field.key}>
        <div className="mb-1 flex items-center justify-between gap-2">
          <label htmlFor={`setting-${field.key}`} className="text-xs font-medium text-slate-200">
            {field.label}
          </label>
          {canReset && (
            <button
              type="button"
              aria-label={`Reset ${field.label}`}
              disabled={saving}
              onClick={() => edit(field.key, defaultDraft)}
              className="text-[11px] text-sky-300 hover:text-sky-200"
            >
              Reset
            </button>
          )}
        </div>
        {renderInput(field, entry)}
        {errors[field.key] && (
          <p role="alert" className="mt-1 text-[11px] text-rose-300">
            {errors[field.key]}
          </p>
        )}
        {field.help && <p className="mt-1 text-[11px] text-slate-400">{field.help}</p>}
        {entry.source === "environment" && (
          <p className="mt-1 text-[11px] text-amber-300">
            Set by an environment variable, so it cannot be changed here.
          </p>
        )}
        {entry.applies === "restart" && (
          <p className="mt-1 text-[11px] text-slate-400">Takes effect after you reopen Alfred.</p>
        )}
        {builtIn.length > 0 && (
          <details className="mt-1 text-[11px] text-slate-400">
            <summary className="cursor-pointer hover:text-slate-200">
              Always on ({builtIn.length})
            </summary>
            <ul className="mt-1 space-y-0.5 break-all font-mono text-[10px] text-slate-300">
              {builtIn.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </details>
        )}
      </div>
    );
  };

  const section = SECTIONS.find((item) => item.id === sectionId) ?? SECTIONS[0];
  const restartLabels = (snapshot?.restart_required ?? []).map(
    (key) => ALL_FIELDS.find((field) => field.key === key)?.label ?? key,
  );
  const problems = Object.entries(snapshot?.problems ?? {});

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Settings"
      className="absolute inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-md"
    >
      <div className="flex h-full max-h-[540px] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/95 shadow-2xl">
        <div className="flex shrink-0 items-center justify-between border-b border-slate-800 px-5 py-3">
          <h2 className="text-sm font-semibold text-slate-100">Settings</h2>
          <button
            type="button"
            aria-label="Close settings"
            onClick={requestClose}
            className="rounded-lg px-2 py-1 text-xs text-slate-400 transition hover:bg-slate-800 hover:text-white"
          >
            ✕
          </button>
        </div>

        <div className="flex min-h-0 flex-1">
          <nav
            aria-label="Settings sections"
            className="flex w-32 shrink-0 flex-col gap-1 border-r border-slate-800 p-3"
          >
            {SECTIONS.map((item) => (
              <button
                key={item.id}
                type="button"
                aria-current={item.id === section.id ? "page" : undefined}
                onClick={() => setSectionId(item.id)}
                className={`flex items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs font-medium transition ${
                  item.id === section.id
                    ? "bg-slate-800 text-white"
                    : "text-slate-400 hover:bg-slate-800/60 hover:text-slate-200"
                }`}
              >
                {item.label}
                {item.fields.some((field) => errors[field.key]) ? (
                  <span title="Needs attention" className="text-rose-400">
                    !
                  </span>
                ) : (
                  item.fields.some((field) => edited.includes(field)) && (
                    <span title="Unsaved changes" className="text-sky-400">
                      •
                    </span>
                  )
                )}
              </button>
            ))}
          </nav>

          <div className="min-w-0 flex-1 space-y-4 overflow-y-auto p-5">
            {failure && (
              <p
                role="alert"
                className="rounded-lg border border-rose-500/40 bg-rose-950/50 px-3 py-2 text-xs text-rose-200"
              >
                {failure}
              </p>
            )}
            {problems.length > 0 && (
              <div className="rounded-lg border border-amber-500/40 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
                <p>Some saved settings could not be used:</p>
                <ul className="mt-1 list-disc pl-4">
                  {problems.map(([key, message]) => (
                    <li key={key}>
                      {ALL_FIELDS.find((field) => field.key === key)?.label ?? key} {message}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {restartLabels.length > 0 && (
              <p className="rounded-lg border border-sky-500/40 bg-sky-950/40 px-3 py-2 text-xs text-sky-200">
                Quit and reopen Alfred to finish changing: {restartLabels.join(", ")}.
              </p>
            )}
            {!snapshot && !failure && <p className="text-xs text-slate-400">Loading…</p>}

            {section.id === "voice" && snapshot && (
              <div>
                <button
                  type="button"
                  disabled={previewing}
                  onClick={() => void previewVoice()}
                  className={BUTTON_CLASS}
                >
                  {previewing ? "Playing…" : "Hear this voice"}
                </button>
                {ttsEngine !== "kokoro" && (
                  <p className="mt-2 text-xs text-amber-300">
                    The Kokoro voices are not installed, so Alfred is using a standard macOS voice.
                  </p>
                )}
                {speechDetectionFailed && (
                  <p className="mt-2 text-xs text-amber-300">
                    Alfred's speech detection could not start, so he listens for any loud sound.
                  </p>
                )}
                {previewError && (
                  <p role="alert" className="mt-2 text-xs text-rose-300">
                    {previewError}
                  </p>
                )}
              </div>
            )}

            {section.fields.map(renderField)}

            {section.id === "model" && snapshot && (
              <div>
                <button
                  type="button"
                  disabled={modelTest === "running"}
                  onClick={() => void testModel()}
                  className={BUTTON_CLASS}
                >
                  {modelTest === "running" ? "Testing…" : "Test connection"}
                </button>
                {modelTest !== null && modelTest !== "running" && (
                  <p
                    role="status"
                    className={`mt-2 text-xs ${modelTest.ok ? "text-emerald-300" : "text-rose-300"}`}
                  >
                    {modelTest.message}
                  </p>
                )}
              </div>
            )}
            {section.id === "services" && (
              <ServicesSection
                services={services}
                actions={serviceActions}
                hiddenCalendars={
                  (snapshot?.settings["services.hidden_calendars"]?.value as string[]) ?? []
                }
                onHideCalendars={async (ids) => {
                  try {
                    setSnapshot(await onSave({ "services.hidden_calendars": ids }));
                  } catch (err) {
                    setFailure(errorMessage(err));
                  }
                }}
              />
            )}
            {section.id === "coding" && snapshot && (
              <CodingProjectsSection
                load={onLoadProjects}
                saved={
                  (snapshot.settings["coding.projects"]?.value as Record<string, CodingProjectSettings>) ?? {}
                }
                onSave={async (projects) => setSnapshot(await onSave({ "coding.projects": projects }))}
              />
            )}
            {section.id === "hotkeys" && <HotkeysSection controls={hotkeys} />}
            {section.id === "skills" && <SkillsSection skills={skills} actions={skillActions} />}
            {section.id === "folders" && (
              <FoldersSection
                actions={folderActions}
                modelHost={remoteHost(String(snapshot?.settings["llm.base_url"]?.value ?? ""))}
              />
            )}
            {section.id === "approvals" && <ApprovalsSection actions={approvals} />}
            {section.id === "privacy" && (
              <PrivacySection
                modelUrl={String(snapshot?.settings["llm.base_url"]?.value ?? "")}
                searchService={String(snapshot?.settings["search.service"]?.value ?? "")}
                pageScripts={String(snapshot?.settings["search.page_scripts"]?.value ?? "")}
                servers={mcpServers}
                onOpenMcp={onOpenMcp}
              />
            )}
            {section.id === "about" && (
              <div className="space-y-3 text-xs text-slate-300">
                <p>
                  Alfred {updateStatus?.current_version ?? ""}
                  {updateStatus && !updateStatus.supported && " (development build)"}
                </p>
                <button
                  type="button"
                  disabled={!updateStatus?.supported}
                  onClick={onOpenUpdates}
                  className={BUTTON_CLASS}
                >
                  Check for updates
                </button>
              </div>
            )}
          </div>
        </div>

        <div className="flex shrink-0 items-center justify-end gap-2 border-t border-slate-800 px-5 py-3">
          {confirmDiscard && dirty ? (
            <>
              <p role="alert" className="mr-auto text-xs text-amber-200">
                Close without saving your changes?
              </p>
              <button type="button" onClick={() => setConfirmDiscard(false)} className={BUTTON_CLASS}>
                Keep editing
              </button>
              <button type="button" onClick={onClose} className={BUTTON_CLASS}>
                Discard changes
              </button>
            </>
          ) : (
            <>
              <p role="status" className="mr-auto text-xs text-slate-400">
                {dirty ? "Unsaved changes" : saved ? "Saved" : ""}
              </p>
              <button
                type="button"
                disabled={!dirty || saving}
                onClick={() => {
                  setDrafts({});
                  setErrors({});
                }}
                className={BUTTON_CLASS}
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={!dirty || saving}
                onClick={() => void save()}
                className={PRIMARY_BUTTON_CLASS}
              >
                {saving ? "Saving…" : "Save"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
