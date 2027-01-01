import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OrbConfirmPopover } from "./OrbConfirmPopover";
import type { ConfirmRequest } from "../lib/types";

describe("OrbConfirmPopover", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-30T12:00:00.000Z"));
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const makeRequest = (overrides: Partial<ConfirmRequest> = {}): ConfirmRequest => ({
    request_id: "req-42",
    tool_name: "run_shell",
    summary: "Run ls -la ~/Desktop",
    args_redacted: { command: "ls -la ~/Desktop", timeout: 10 },
    destructive: false,
    expires_at: Date.now() / 1000 + 48,
    ...overrides,
  });

  it("renders tool name, summary, redacted args, and live countdown", () => {
    const onResolve = vi.fn();
    render(<OrbConfirmPopover request={makeRequest()} onResolve={onResolve} onMore={vi.fn()} />);

    expect(screen.getByText(/run_shell/)).toBeInTheDocument();
    expect(screen.getByText("Run ls -la ~/Desktop")).toBeInTheDocument();
    expect(screen.getByText(/command: ls -la ~\/Desktop/)).toBeInTheDocument();
    expect(screen.getByText("48s")).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByText("45s")).toBeInTheDocument();
  });

  it("calls onResolve(id, true) when Allow is clicked and onResolve(id, false) when Deny is clicked", () => {
    const onResolve = vi.fn();
    render(<OrbConfirmPopover request={makeRequest()} onResolve={onResolve} onMore={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /allow/i }));
    expect(onResolve).toHaveBeenCalledWith("req-42", true);

    fireEvent.click(screen.getByRole("button", { name: /deny/i }));
    expect(onResolve).toHaveBeenCalledWith("req-42", false);
  });

  it("offers More only when a longer approval is available", () => {
    const onMore = vi.fn();
    const onResolve = vi.fn();
    const { rerender } = render(
      <OrbConfirmPopover request={makeRequest()} onResolve={onResolve} onMore={onMore} />,
    );
    expect(screen.queryByRole("button", { name: "More…" })).not.toBeInTheDocument();
    const options = [{ id: "always", label: "Always let Alfred run it" }];
    rerender(
      <OrbConfirmPopover request={makeRequest({ options })} onResolve={onResolve} onMore={onMore} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "More…" }));
    expect(onMore).toHaveBeenCalledOnce();
    expect(onResolve).not.toHaveBeenCalled();
  });

  it("sends a request that needs review to the HUD instead of allowing it here", () => {
    render(
      <OrbConfirmPopover
        request={makeRequest({ needs_review: true, note: "Check this." })}
        onResolve={vi.fn()}
        onMore={vi.fn()}
      />,
    );
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Deny", "More…"]);
  });

  it("shows destructive warning styling when destructive is true", () => {
    const onResolve = vi.fn();
    render(
      <OrbConfirmPopover
        request={makeRequest({
          request_id: "req-danger",
          tool_name: "delete_file",
          summary: "Delete temporary build folder",
          destructive: true,
        })}
        onResolve={onResolve}
        onMore={vi.fn()}
      />,
    );

    expect(screen.getByText(/destructive/i)).toBeInTheDocument();
    expect(screen.getByText(/delete_file/)).toBeInTheDocument();
  });

  it("renders nothing when request is null", () => {
    const { container } = render(
      <OrbConfirmPopover request={null} onResolve={vi.fn()} onMore={vi.fn()} />,
    );
    expect(container.firstChild).toBeNull();
  });
});
