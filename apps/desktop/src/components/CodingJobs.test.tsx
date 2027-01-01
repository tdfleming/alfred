import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CodingActions, CodingJobRecord, CodingRequest, CodingReview } from "../lib/types";
import { CodingJobsModal } from "./CodingJobsModal";
import { CodingProjectsSection } from "./CodingProjectsSection";

const job: CodingJobRecord = {
  id: "j1", agent: "claude", mode: "edit", project_path: "/p/shop", prompt: "Fix the discount.",
  status: "completed", cli_session_id: "s", rex_session_id: null, rex_block_id: null,
  output: "All fixed.", error: "", exit_code: null, created_at: "", started_at: null, finished_at: null,
  steps: ["Making a separate copy of the project", "Editing cart.py"],
  work_copy: { folder: "/c", branch: "alfred/j1" }, snapshot: "abc", outcome: "", request: null,
  tests: { command: "pytest", passed: false, output: "1 failed" },
};
const review: CodingReview = {
  snapshot: "abc",
  files: [
    { path: "cart.py", change: "changed", added: 1, removed: 1 },
    { path: "logo.png", change: "added", added: null, removed: null },
  ],
  diff:
    "diff --git a/cart.py b/cart.py\nindex 1..2 100644\n--- a/cart.py\n+++ b/cart.py\n@@ -1 +1 @@\n-old line\n+new line\n" +
    "diff --git a/logo.png b/logo.png\nBinary files /dev/null and b/logo.png differ\n",
  diff_cut: false, warnings: ["Has 1 fewer test than before."],
  tests: job.tests, test_command: "pytest", bytes: 52_000_000,
};

function show(jobs: CodingJobRecord[] = [job], found: CodingReview = review) {
  const actions = {
    review: vi.fn().mockResolvedValue(found), checkAgain: vi.fn().mockResolvedValue(undefined),
    sendBack: vi.fn().mockResolvedValue(undefined), use: vi.fn().mockResolvedValue(undefined),
    discard: vi.fn().mockResolvedValue(undefined), projects: vi.fn(),
    answer: vi.fn().mockResolvedValue(undefined),
  } satisfies CodingActions;
  const modal = (list: CodingJobRecord[]) => (
    <CodingJobsModal
      connected jobs={list} actions={actions} activeProject={null} onClose={vi.fn()}
      onRefresh={vi.fn()} onCancel={vi.fn()} onOpenInRex={vi.fn()}
    />
  );
  const view = render(modal(jobs));
  return { actions, update: (list: CodingJobRecord[]) => view.rerender(modal(list)) };
}
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

afterEach(cleanup);

describe("coding jobs", () => {
  it("shows the latest step of a running job, and all of them on request", () => {
    const started_at = new Date(Date.now() - 200_000).toISOString();
    show([{ ...job, status: "running", output: "", tests: null, started_at }]);
    expect(screen.getByRole("status")).toHaveTextContent("Editing cart.py… (3 min)");
    expect(screen.queryByRole("button", { name: "Review" })).not.toBeInTheDocument();
    click("Details");
    expect(within(screen.getByRole("list", { name: "Steps" })).getAllByRole("listitem")).toHaveLength(2);
  });

  it("shows what really changed, and uses exactly that", async () => {
    const { actions, update } = show();
    expect(screen.getByText(/waiting for your review\. the tests failed/i)).toBeInTheDocument();
    click("Review");
    expect(await screen.findByText("2 files changed")).toBeInTheDocument();
    expect(screen.getByText("(not checked)")).toBeInTheDocument();
    expect(screen.getByText("+new line")).toBeInTheDocument();
    expect(screen.getByText(/Binary files/)).toBeInTheDocument();
    expect(screen.getByText("1 failed")).toBeVisible();
    expect(screen.getByText(/1 fewer test/)).toBeInTheDocument();
    expect(screen.getByText(/52 MB/)).toBeInTheDocument();
    click("Use these changes");
    await waitFor(() => expect(actions.use).toHaveBeenCalledWith("j1", "abc"));
    update([{ ...job, outcome: "used", work_copy: null }]);
    expect(screen.getByText(/in your project, uncommitted/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Use these changes" })).not.toBeInTheDocument();
  });

  it("shows why changes could not be used", async () => {
    const { actions } = show();
    actions.use.mockRejectedValue(new Error("Nothing was changed: cart.py"));
    click("Review");
    await screen.findByText("2 files changed");
    click("Use these changes");
    expect(await screen.findByRole("alert")).toHaveTextContent("Nothing was changed: cart.py");
    expect(screen.getByRole("button", { name: "Use these changes" })).toBeEnabled();
  });

  it("asks before discarding, and sends back with a comment", async () => {
    const { actions } = show();
    click("Review");
    await screen.findByText("2 files changed");
    click("Discard");
    expect(actions.discard).not.toHaveBeenCalled();
    click("Keep");
    click("Send back…");
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("What should change?"), { target: { value: " Fix it. " } });
    click("Send");
    await waitFor(() => expect(actions.sendBack).toHaveBeenCalledWith("j1", "Fix it."));
    await waitFor(() => expect(screen.getByRole("button", { name: "Discard" })).toBeEnabled());
    click("Discard");
    click("Delete");
    await waitFor(() => expect(actions.discard).toHaveBeenCalledWith("j1"));
  });

  it("can't use a job that changed nothing", async () => {
    show([job], { ...review, files: [], diff: "" });
    click("Review");
    expect(await screen.findByText("No files were changed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use these changes" })).toBeDisabled();
  });
});

describe("requests from an agent", () => {
  const request: CodingRequest = {
    id: "r1", kind: "permission", title: "Run this command?", detail: "rm -r build\n# second line",
    folder: "/c", reason: "Tidy up", warnings: ["Hidden characters."], questions: [],
    expires_at: Date.now() / 1000 + 1_500,
  };
  const waiting = (given: Partial<CodingRequest> = {}): CodingJobRecord => ({
    ...job, status: "running", request: { ...request, ...given },
  });

  it("shows a whole command, and allows it once or for the job", async () => {
    const { actions } = show([waiting()]);
    expect(screen.getByText("Waiting for you")).toBeInTheDocument();
    expect(screen.getByText(/rm -r build/)).toHaveTextContent("# second line");
    expect(screen.getByText(/Tidy up/)).toBeInTheDocument();
    expect(screen.getByText(/Hidden characters/)).toBeInTheDocument();
    expect(screen.getByText("Waits 25 more min")).toBeInTheDocument();
    actions.answer.mockRejectedValueOnce(new Error("No longer waiting."));
    click("Allow once");
    expect(actions.answer).toHaveBeenCalledWith("j1", { request_id: "r1", allow: true });
    expect(await screen.findByRole("alert")).toHaveTextContent("No longer waiting.");
    click("Allow for this job");
    expect(actions.answer).toHaveBeenLastCalledWith("j1", { request_id: "r1", allow: true, for_job: true });
    expect(screen.getByRole("button", { name: "Deny" })).toBeDisabled();
  });

  it("needs an answer to every question, chosen or typed", () => {
    const choices = ["A", "B"].map((value) => ({ value, label: value, description: "" }));
    const { actions } = show([
      waiting({
        kind: "question", title: "claude has a question", detail: "",
        questions: [
          { key: "q1", text: "Which?", choices, several: false, free: true },
          { key: "q2", text: "Where?", choices: [...choices, { value: "C", label: "C", description: "" }], several: true, free: false },
        ],
      }),
    ]);
    const which = within(screen.getByRole("group", { name: "Which?" }));
    const where = within(screen.getByRole("group", { name: "Where?" }));
    fireEvent.click(which.getByLabelText("A"));
    expect(screen.getByRole("button", { name: "Answer" })).toBeDisabled();
    fireEvent.click(where.getByLabelText("B"));
    fireEvent.click(where.getByLabelText("C"));
    fireEvent.change(which.getByRole("textbox"), { target: { value: " Neither " } });
    expect(which.getByLabelText("A")).not.toBeChecked();
    click("Answer");
    expect(actions.answer).toHaveBeenCalledWith("j1", {
      request_id: "r1", allow: true, answers: { q1: ["Neither"], q2: ["B", "C"] },
    });
  });
});

describe("project settings", () => {
  it("fills in suggestions only when asked, and keeps other projects", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <CodingProjectsSection
        load={vi.fn().mockResolvedValue([
          { path: "/p/shop", name: "shop", suggested: { setup: "npm ci", test: "npm test" } },
        ])}
        saved={{ "/p/other": { test: "make test" } }}
        onSave={onSave}
      />,
    );
    await screen.findByRole("option", { name: "shop" });
    fireEvent.change(screen.getByLabelText("Settings for one project"), { target: { value: "/p/shop" } });
    expect(screen.getByLabelText("Test command")).toHaveValue("");
    click("Fill in suggestions");
    fireEvent.change(screen.getByLabelText("Setup command"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Time limit in minutes"), { target: { value: "45" } });
    click("Save project");
    expect(await screen.findByText("Project saved")).toBeInTheDocument();
    expect(onSave).toHaveBeenCalledWith({
      "/p/other": { test: "make test" },
      "/p/shop": { test: "npm test", minutes: 45 },
    });
  });
});
