import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useHotkeys } from "../hooks/useHotkeys";
import { HotkeysSection, pressedKeys } from "./HotkeysSection";

const invokeMock = vi.fn();
const handlers: Record<string, (event: { payload: unknown }) => void> = {};

vi.mock("@tauri-apps/api/core", () => ({ invoke: (...args: unknown[]) => invokeMock(...args) }));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (name: string, handler: (event: { payload: unknown }) => void) => {
    handlers[name] = handler;
    return () => {};
  },
}));
vi.mock("../lib/client", () => ({ isTauriRuntime: () => true }));

const send = (name: string, payload: unknown) => act(() => handlers[name]({ payload }));

function Section() {
  return <HotkeysSection controls={useHotkeys()} />;
}

async function open(listen: string | null = "⌥Space") {
  invokeMock.mockImplementation(async (name: string) =>
    name === "get_hotkeys" ? { listen, stop: "⌃⌥Q", problem: null } : undefined,
  );
  const view = render(<Section />);
  await waitFor(() => expect(invokeMock).toHaveBeenCalledWith("get_hotkeys"));
  await act(async () => {});
  return view;
}

describe("HotkeysSection", () => {
  beforeEach(() => invokeMock.mockReset());
  afterEach(cleanup);

  it("tries new keys and shows them once they arrive", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Change Emergency stop" }));
    fireEvent.keyDown(window, { code: "ControlLeft", ctrlKey: true });
    expect(invokeMock).not.toHaveBeenCalledWith("try_hotkey", expect.anything());
    fireEvent.keyDown(window, { code: "KeyK", ctrlKey: true, metaKey: true });
    expect(invokeMock).toHaveBeenCalledWith("try_hotkey", {
      action: "stop",
      keys: "Control+Super+KeyK",
    });
    expect(screen.getByText(/Press them once more/)).toBeInTheDocument();
    expect(screen.getByText("⌃⌥Q")).toBeInTheDocument();

    send("hotkeys_changed", { listen: "⌥Space", stop: "⌃⌘K", problem: null });
    send("hotkey_trial", { action: "stop", problem: null });
    expect(screen.getByText("⌃⌘K")).toBeInTheDocument();
    expect(screen.getByText("These keys work and are saved.")).toBeInTheDocument();
  });

  it("says why keys were not accepted", async () => {
    await open();
    invokeMock.mockRejectedValueOnce("⌘C is taken.");
    fireEvent.click(screen.getByRole("button", { name: "Change Listen" }));
    fireEvent.keyDown(window, { code: "KeyC", metaKey: true });
    expect(await screen.findByText("⌘C is taken.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Change Listen" }));
    fireEvent.keyDown(window, { code: "F6" });
    send("hotkey_trial", { action: "listen", problem: "Those keys never reached Alfred." });
    expect(screen.getByRole("alert")).toHaveTextContent("never reached");
    expect(screen.getByText("⌥Space")).toBeInTheDocument();
  });

  it("uses Escape to give up, without closing Settings", async () => {
    await open();
    const settings = vi.fn();
    window.addEventListener("keydown", settings);
    fireEvent.click(screen.getByRole("button", { name: "Change Listen" }));
    fireEvent.keyDown(window, { code: "Escape" });
    window.removeEventListener("keydown", settings);
    expect(settings).not.toHaveBeenCalled();
    expect(screen.queryByText(/Press the keys/)).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalledWith("try_hotkey", expect.anything());
  });

  it("gives up when the section is closed", async () => {
    const view = await open();
    fireEvent.click(screen.getByRole("button", { name: "Change Listen" }));
    fireEvent.keyDown(window, { code: "F6" });
    view.unmount();
    expect(invokeMock).toHaveBeenCalledWith("cancel_hotkey_trial");
  });

  it("can turn off only the listen keys", async () => {
    await open();
    expect(screen.getAllByRole("button", { name: "Turn off" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    expect(invokeMock).toHaveBeenCalledWith("turn_off_listen_hotkey");
    send("hotkeys_changed", { listen: null, stop: "⌃⌥Q", problem: null });
    expect(screen.getByText("Off")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Turn off" })).not.toBeInTheDocument();
  });

  it("names keys by where they are, not what they type", () => {
    const event = new KeyboardEvent("keydown", { code: "Space", key: "\u00a0", altKey: true });
    expect(pressedKeys(event)).toBe("Alt+Space");
  });
});
