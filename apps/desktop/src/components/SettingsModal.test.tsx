import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SidecarRequestError } from "../lib/client";
import type { SettingEntry, SettingsSnapshot } from "../lib/types";
import { SettingsModal, type SettingsModalProps } from "./SettingsModal";

function entry(value: unknown, overrides: Partial<SettingEntry> = {}): SettingEntry {
  return { value, default: value, source: "default", applies: "now", ...overrides };
}

function makeSnapshot(overrides: Partial<SettingsSnapshot> = {}): SettingsSnapshot {
  return {
    settings: {
      persona: entry("A dry British butler."),
      "safety.confirm_timeout_seconds": entry(60),
      "llm.base_url": entry("http://127.0.0.1:8001/v1"),
      "llm.model": entry("FromEnv", { source: "environment" }),
      "llm.api_key": entry("••••", { default: "", source: "user" }),
      effort_mode: entry("high", { default: "auto", source: "user" }),
      "voice.tts_voice": entry("bm_george"),
      "voice.tts_speed": entry(1),
      "voice.aliases": entry(["alfrad", "alfredo"]),
      "voice.stt_model": entry("whisper", { applies: "restart" }),
      "safety.blocked_shell_patterns": entry(["sudo", "mine"], {
        default: ["sudo"],
        source: "user",
      }),
    },
    restart_required: [],
    problems: {},
    ...overrides,
  };
}

async function open(overrides: Partial<SettingsModalProps> = {}) {
  const props: SettingsModalProps = {
    revision: 0,
    availableVoices: [
      { id: "bm_george", label: "George" },
      { id: "bm_lewis", label: "Lewis" },
    ],
    ttsEngine: "kokoro",
    speechDetectionFailed: false,
    hotkeys: {
      hotkeys: { listen: "⌥Space", stop: "⌃⌥Q", problem: null }, trying: null, result: null,
      tryKeys: vi.fn(), cancel: vi.fn(), turnOffListen: vi.fn(),
    },
    mcpServers: [],
    updateStatus: null,
    approvals: { load: vi.fn(), add: vi.fn(), remove: vi.fn() },
    skills: [],
    skillActions: {
      refresh: vi.fn().mockResolvedValue(undefined), review: vi.fn(), setOn: vi.fn(),
      add: vi.fn(), reveal: vi.fn(),
    },
    serviceActions: { load: vi.fn().mockResolvedValue({}), check: vi.fn() },
    folderActions: { list: vi.fn().mockResolvedValue([]), add: vi.fn(), remove: vi.fn() },
    onLoadProjects: vi.fn().mockResolvedValue([]),
    covered: false,
    onLoad: vi.fn().mockResolvedValue(makeSnapshot()),
    onSave: vi.fn().mockResolvedValue(makeSnapshot()),
    onTestModel: vi.fn(),
    onPreviewVoice: vi.fn().mockResolvedValue(undefined),
    onOpenMcp: vi.fn(),
    onOpenUpdates: vi.fn(),
    onClose: vi.fn(),
    ...overrides,
  };
  const view = render(<SettingsModal {...props} />);
  await screen.findByLabelText("Personality");
  return { props, view };
}

const go = (name: string) => fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${name}`) }));
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));

afterEach(cleanup);

describe("SettingsModal", () => {
  it("offers the mail services Alfred found, and saves the choice", async () => {
    const snapshot = makeSnapshot();
    snapshot.settings["services.mail"] = entry("auto");
    snapshot.settings["services.calendar"] = entry("auto");
    snapshot.settings["services.hidden_calendars"] = entry([]);
    const options = [
      { value: "auto", label: "Choose for me" },
      { value: "apple", label: "Apple Mail" },
      { value: "mcp:hyperbox", label: "hyperbox" },
    ];
    const state = { using: "mcp:hyperbox", label: "hyperbox", connected: true, options };
    const { props } = await open({
      onLoad: vi.fn().mockResolvedValue(snapshot),
      serviceActions: {
        load: vi.fn().mockResolvedValue({ mail: state, calendar: state }), check: vi.fn(),
      },
    });
    go("Mail & Calendar");
    const mail = await screen.findByLabelText("Mail");
    await waitFor(() => expect(mail).toHaveTextContent("Choose for meApple Mailhyperbox"));
    type("Mail", "apple");
    save();
    await screen.findByText("Saved");
    expect(props.onSave).toHaveBeenCalledWith({ "services.mail": "apple" });
  });

  it("saves only edited settings, across sections, with the right types", async () => {
    const { props } = await open();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    type("Approval time limit (seconds)", "90");
    go("Voice");
    type("Voice", "bm_lewis");
    type("Other spellings", " alfie \n\nalf");
    type("Speaking speed", "1.1");
    type("Speaking speed", "1");
    go("Safety");
    type("Blocked commands", "mine\nshutdown");
    save();
    await screen.findByText("Saved");
    expect(props.onSave).toHaveBeenCalledWith({
      "safety.confirm_timeout_seconds": 90,
      "voice.tts_voice": "bm_lewis",
      "voice.aliases": ["alfie", "alf"],
      "safety.blocked_shell_patterns": ["sudo", "mine", "shutdown"],
    });
  });

  it("never sends an empty number, which would reset the setting", async () => {
    const { props } = await open();
    type("Approval time limit (seconds)", "");
    save();
    expect(await screen.findByText("Enter a number.")).toBeInTheDocument();
    expect(props.onSave).not.toHaveBeenCalled();
  });

  it("shows the sidecar's message beside the rejected setting and keeps the edit", async () => {
    const body = JSON.stringify({ detail: { "llm.base_url": "must be an address" } });
    await open({ onSave: vi.fn().mockRejectedValue(new SidecarRequestError("failed", body)) });
    go("Model");
    type("Server address", "example.com");
    go("General");
    save();
    expect(await screen.findByText("must be an address")).toBeInTheDocument();
    expect(screen.getByLabelText("Server address")).toHaveValue("example.com");
  });

  it("plays the chosen voice and speed before they are saved", async () => {
    const { props } = await open();
    go("Voice");
    type("Voice", "bm_lewis");
    type("Speaking speed", "5");
    fireEvent.click(screen.getByRole("button", { name: "Hear this voice" }));
    expect(screen.getByText("Choose a speed from 0.75 to 1.4 first.")).toBeInTheDocument();
    type("Speaking speed", "1.2");
    fireEvent.click(screen.getByRole("button", { name: "Hear this voice" }));
    await screen.findByRole("button", { name: "Hear this voice" });
    expect(props.onPreviewVoice).toHaveBeenCalledOnce();
    expect(props.onPreviewVoice).toHaveBeenCalledWith({ voice: "bm_lewis", speed: 1.2 });
    expect(props.onSave).not.toHaveBeenCalled();
  });

  it("resets to the default and locks settings from the environment", async () => {
    const { props } = await open();
    go("Model");
    expect(screen.getByLabelText("Model name")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Reset Reasoning effort" }));
    save();
    await waitFor(() => expect(props.onSave).toHaveBeenCalledWith({ effort_mode: "auto" }));
  });

  it("asks before closing with unsaved changes", async () => {
    const { props } = await open();
    type("Personality", "Cheerful");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(props.onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.getByLabelText("Personality")).toHaveValue("Cheerful");
    fireEvent.click(screen.getByRole("button", { name: "Close settings" }));
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(props.onClose).toHaveBeenCalledOnce();
  });

  it("keeps an edit when another window saves settings", async () => {
    const { props, view } = await open();
    type("Personality", "Cheerful");
    const changed = makeSnapshot();
    changed.settings["safety.confirm_timeout_seconds"] = entry(120);
    view.rerender(
      <SettingsModal {...props} revision={1} onLoad={vi.fn().mockResolvedValue(changed)} />,
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Approval time limit (seconds)")).toHaveValue(120),
    );
    expect(screen.getByLabelText("Personality")).toHaveValue("Cheerful");
  });

  it("tests the edited address and reports problems and pending restarts", async () => {
    const onTestModel = vi.fn().mockResolvedValue({ ok: false, message: "No server" });
    await open({
      onTestModel,
      onLoad: vi.fn().mockResolvedValue(
        makeSnapshot({
          restart_required: ["voice.stt_model"],
          problems: { "voice.tts_speed": "is too high" },
        }),
      ),
    });
    expect(screen.getByText(/finish changing: Speech recognition model/)).toBeInTheDocument();
    expect(screen.getByText("Speaking speed is too high")).toBeInTheDocument();
    go("Model");
    type("Server address", "http://localhost:9/v1");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("No server")).toBeInTheDocument();
    expect(onTestModel).toHaveBeenCalledWith("http://localhost:9/v1", "FromEnv", "••••");
  });

  it.each([
    ["http://127.0.0.1:8001/v1", "Your chats with the model"],
    ["https://api.example.com/v1", "The model server"],
  ])("says where chats go when the model is at %s", async (url, text) => {
    const snapshot = makeSnapshot();
    snapshot.settings["llm.base_url"] = entry(url);
    await open({ onLoad: vi.fn().mockResolvedValue(snapshot) });
    go("Privacy");
    expect(screen.getByText(new RegExp(text))).toBeInTheDocument();
    expect(screen.queryByText("api.example.com") !== null).toBe(url.includes("example"));
  });

  it.each([
    ["firecrawl", /go to Firecrawl/],
    ["browser", /open in your browser, using DuckDuckGo/],
  ])("says where searches go with %s", async (service, text) => {
    const snapshot = makeSnapshot();
    snapshot.settings["search.service"] = entry(service);
    await open({ onLoad: vi.fn().mockResolvedValue(snapshot) });
    go("Privacy");
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it.each(["webkit", "off"])("says whether page scripts are run with %s", async (choice) => {
    const snapshot = makeSnapshot();
    snapshot.settings["search.page_scripts"] = entry(choice);
    await open({ onLoad: vi.fn().mockResolvedValue(snapshot) });
    go("Privacy");
    expect(screen.queryByText(/empty without its scripts, they are run/) !== null).toBe(
      choice === "webkit",
    );
  });

  it("hides the saved API key and can remove it", async () => {
    const { props } = await open();
    go("Model");
    expect(screen.getByLabelText("API key")).toHaveAttribute("type", "password");
    fireEvent.click(screen.getByRole("button", { name: "Reset API key" }));
    save();
    await screen.findByText("Saved");
    expect(props.onSave).toHaveBeenCalledWith({ "llm.api_key": "" });
  });
});
