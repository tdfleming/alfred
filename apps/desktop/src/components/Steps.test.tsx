import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ChatStep } from "../lib/types";
import { Steps } from "./Steps";

const step = (changes: Partial<ChatStep>): ChatStep => ({
  id: "1", name: "run_shell", summary: "Run shell command: git status", status: "ok", approval: "",
  duration_ms: 1200, arguments: { command: "git status" }, result: "clean", kept: true, ...changes,
});

describe("Steps", () => {
  it("counts what went wrong and stays closed until opened", () => {
    render(
      <Steps
        working={false}
        steps={[step({}), step({ status: "error" }), step({ status: "denied", approval: "user" })]}
      />,
    );
    const line = screen.getByRole("button", { name: /3 steps, 1 failed, 1 declined/ });
    expect(screen.queryByRole("list")).toBeNull();
    fireEvent.click(line);
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
    expect(screen.getByText(/you said no/)).toBeInTheDocument();
  });

  it("is open while Alfred works", () => {
    render(<Steps working steps={[step({ status: "running" })]} />);
    expect(screen.getByLabelText("Running")).toBeInTheDocument();
    expect(screen.getByText("Run shell command: git status")).toBeInTheDocument();
  });

  it.each<[Partial<ChatStep>, string]>([
    [{ approval: "user" }, "you approved it"],
    [{ approval: "user_changed" }, "you approved it, after changing something"],
    [{ approval: "user", status: "error" }, "you approved it, but failed"],
    [{ approval: "rule" }, "allowed by a saved rule"],
    [{ approval: "chat" }, "allowed for this chat"],
    [{ approval: "rule", status: "denied" }, "a saved rule doesn't allow it"],
    [{ approval: "changed", status: "denied" }, "it had changed since you were asked"],
    [{ approval: "user", status: "timeout" }, "no answer in time"],
    [{ status: "blocked" }, "Alfred's rules don't allow it"],
    [{ status: "cancelled" }, "stopped"],
  ])("says how it was decided and ended: %o", (changes, text) => {
    render(<Steps working steps={[step(changes)]} />);
    expect(screen.getByText(/·/).textContent).toContain(text);
    if (text === "no answer in time") {
      expect(screen.queryByText(/approved/)).toBeNull();
    }
  });

  it("shows what went in and what came back", () => {
    const { rerender } = render(<Steps working steps={[step({})]} />);
    fireEvent.click(screen.getByRole("button", { name: /git status/ }));
    expect(screen.getByText("clean")).toBeInTheDocument();
    expect(screen.getByText(/1\.2 s/)).toBeInTheDocument();
    rerender(<Steps working steps={[step({ kept: false, result: "" })]} />);
    expect(screen.getByText("What came back was not kept.")).toBeInTheDocument();
  });

  it("shows older steps by name", () => {
    render(<Steps working steps={[step({ summary: "", duration_ms: null })]} />);
    expect(screen.getByText("run_shell")).toBeInTheDocument();
  });
});
