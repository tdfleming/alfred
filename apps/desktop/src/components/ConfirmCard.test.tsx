import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ConfirmRequest } from "../lib/types";
import { ConfirmCard } from "./ConfirmCard";

const request: ConfirmRequest = {
  request_id: "r1",
  tool_name: "write_file",
  summary: "Write file",
  args_redacted: {},
  destructive: false,
  expires_at: Date.now() / 1000 + 60,
  options: [
    { id: "chat", label: "For this chat, let Alfred write files in ~/Reports" },
    { id: "always", label: "Always let Alfred write files in ~/Reports" },
  ],
};
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

afterEach(cleanup);

describe("ConfirmCard", () => {
  it("shows the exact scope before a longer approval is given", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard request={request} onResolve={onResolve} />);
    click("Always allow…");
    expect(screen.getByText("Always let Alfred write files in ~/Reports?")).toBeInTheDocument();
    expect(onResolve).not.toHaveBeenCalled();

    click("Back");
    click("Allow for this chat…");
    expect(screen.getByText(/^For this chat, let Alfred write files/)).toBeInTheDocument();
    click("Yes, allow");
    expect(onResolve.mock.calls).toEqual([["r1", true, "chat"]]);
  });

  it("shows the risk note", () => {
    render(<ConfirmCard request={{ ...request, note: "Check this." }} onResolve={vi.fn()} />);
    expect(screen.getByText("Check this.")).toBeInTheDocument();
  });

  it("allows once by default, and only that when nothing longer is offered", () => {
    const onResolve = vi.fn();
    const { rerender } = render(<ConfirmCard request={request} onResolve={onResolve} />);
    click("Allow once");
    expect(onResolve.mock.calls).toEqual([["r1", true]]);
    rerender(<ConfirmCard request={{ ...request, options: [] }} onResolve={onResolve} />);
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Deny", "Allow once"]);
  });
});
