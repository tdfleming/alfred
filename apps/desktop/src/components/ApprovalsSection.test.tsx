import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApprovalRule } from "../lib/types";
import { ApprovalsSection } from "./ApprovalsSection";

afterEach(cleanup);

describe("ApprovalsSection", () => {
  it("lists, removes and adds rules", async () => {
    let rules: ApprovalRule[] = [
      {
        id: 7,
        effect: "allow",
        tool_name: "write_file",
        label: "write files in ~/Reports",
        last_used_at: "2026-12-31T12:00:00Z",
        use_count: 3,
      },
    ];
    const actions = {
      load: vi.fn(async () => ({ rules, tools: ["run_shell", "write_file"] })),
      add: vi.fn(async () => undefined),
      remove: vi.fn(async () => {
        rules = [];
      }),
    };
    render(<ApprovalsSection actions={actions} />);
    expect(await screen.findByText("write files in ~/Reports")).toBeInTheDocument();
    expect(screen.getByText("Always allowed")).toBeInTheDocument();
    expect(screen.getByText(/^Used 3 times, last on/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove rule: write files in ~/Reports" }));
    expect(await screen.findByText("No saved rules.")).toBeInTheDocument();
    expect(actions.remove).toHaveBeenCalledWith(7);

    await waitFor(() => expect(screen.getByRole("button", { name: "Add" })).toBeDisabled());
    fireEvent.change(screen.getByLabelText("Tool"), { target: { value: "run_shell" } });
    fireEvent.change(screen.getByLabelText("Restriction"), { target: { value: "deny" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(actions.add).toHaveBeenCalledWith("run_shell", "deny"));
    await waitFor(() => expect(actions.load).toHaveBeenCalledTimes(3));
  });

  it("shows a failure", async () => {
    const load = vi.fn().mockRejectedValue(new Error("Alfred is not connected yet."));
    render(<ApprovalsSection actions={{ load, add: vi.fn(), remove: vi.fn() }} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Alfred is not connected yet.");
  });
});
