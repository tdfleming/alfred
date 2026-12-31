import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useUpdater } from "../hooks/useUpdater";
import type { UpdateStatus } from "../lib/types";
import { UpdateModal } from "./UpdateModal";

const listeners = new Map<string, (event: { payload: unknown }) => void>();
const invokeMock = vi.fn();

vi.mock("@tauri-apps/api/core", () => ({
  invoke: (...args: unknown[]) => invokeMock(...args),
}));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (name: string, handler: (event: { payload: unknown }) => void) => {
    listeners.set(name, handler);
    return () => listeners.delete(name);
  },
}));

const AVAILABLE: UpdateStatus = {
  current_version: "0.2.0",
  supported: true,
  phase: "available",
  version: "0.3.0",
  notes: "**Faster** replies",
  error: null,
};

function renderModal(overrides: Partial<UpdateStatus>) {
  const handlers = { onCheck: vi.fn(), onInstall: vi.fn(), onClose: vi.fn() };
  render(<UpdateModal status={{ ...AVAILABLE, ...overrides }} {...handlers} />);
  return handlers;
}

afterEach(() => {
  cleanup();
  listeners.clear();
  invokeMock.mockReset();
  Reflect.deleteProperty(window, "__TAURI_INTERNALS__");
});

describe("UpdateModal", () => {
  it("shows the new version and notes, and installs only on request", () => {
    const handlers = renderModal({});
    expect(screen.getByText("Alfred 0.3.0 is available.")).toBeInTheDocument();
    expect(screen.getByText("Faster")).toBeInTheDocument();
    expect(handlers.onInstall).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Install and restart" }));
    expect(handlers.onInstall).toHaveBeenCalledOnce();
  });

  it("explains why an install was refused and allows another try", () => {
    renderModal({ error: "A coding job is running." });
    expect(screen.getByRole("alert")).toHaveTextContent("A coding job is running.");
    expect(screen.getByRole("button", { name: "Install and restart" })).toBeEnabled();
  });

  it("disables actions while installing and hides them in development builds", () => {
    renderModal({ phase: "installing" });
    expect(screen.getByRole("button", { name: "Install and restart" })).toBeDisabled();
    cleanup();
    renderModal({ supported: false, version: null, notes: null, phase: "idle" });
    expect(screen.queryByRole("button", { name: "Check again" })).not.toBeInTheDocument();
  });
});

describe("useUpdater", () => {
  it("loads the current status, follows events, and opens from the menu", async () => {
    Object.assign(window, { __TAURI_INTERNALS__: {} });
    invokeMock.mockResolvedValue({ ...AVAILABLE, phase: "idle", version: null });
    const onOpen = vi.fn();
    const onOpenSettings = vi.fn();
    const { result } = renderHook(() => useUpdater(onOpen, onOpenSettings));
    await waitFor(() => expect(result.current.status?.phase).toBe("idle"));

    act(() => listeners.get("update_status")?.({ payload: AVAILABLE }));
    expect(result.current.status?.version).toBe("0.3.0");
    act(() => listeners.get("open_updates")?.({ payload: null }));
    expect(onOpen).toHaveBeenCalledOnce();
    act(() => listeners.get("open_settings")?.({ payload: null }));
    expect(onOpenSettings).toHaveBeenCalledOnce();

    result.current.install();
    await waitFor(() => expect(invokeMock).toHaveBeenCalledWith("install_update"));
  });
});
