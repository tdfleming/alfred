import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryTab } from "./MemoryTab";

const DATE = "2026-05-04T10:00:00Z";

function open(onUpdate = vi.fn().mockResolvedValue(undefined)) {
  const onOpenChat = vi.fn();
  render(
    <MemoryTab
      memories={[
        { id: 1, content: "Lives in York", created_at: DATE, session_id: "s1", session_title: "Moving", loaded: true },
        { id: 2, content: "Bank code", created_at: DATE, session_id: "gone", session_title: null, private: true, loaded: false },
        { id: 3, content: "Old detail", created_at: DATE, loaded: false },
      ]}
      busy={false}
      onRefresh={vi.fn()}
      onDelete={vi.fn()}
      onOpenChat={onOpenChat}
      onUpdate={onUpdate}
    />,
  );
  return { onUpdate, onOpenChat };
}

const edit = (text: string) => {
  fireEvent.click(screen.getByRole("button", { name: "Edit fact: Lives in York" }));
  fireEvent.change(screen.getByLabelText("Memory text"), { target: { value: text } });
};

afterEach(cleanup);

describe("MemoryTab", () => {
  it("links to the chat a memory came from, unless it was deleted", () => {
    const { onOpenChat } = open();
    fireEvent.click(screen.getByRole("button", { name: /Moving/ }));
    expect(onOpenChat).toHaveBeenCalledWith("s1");
    expect(screen.getAllByText("May 4")).toHaveLength(2);
  });

  it("says which memories Alfred does not always see", () => {
    open();
    expect(screen.getByText("Private: found only by searching")).toBeInTheDocument();
    expect(screen.getByText("Looked up when needed")).toBeInTheDocument();
    // Pinning can't make a private memory load, so it isn't offered.
    expect(screen.queryByRole("button", { name: "Pin fact: Bank code" })).not.toBeInTheDocument();
  });

  it("edits, pins and changes privacy", async () => {
    const { onUpdate } = open();
    edit(" Lives in Leeds ");
    fireEvent.keyDown(screen.getByLabelText("Memory text"), { key: "Enter" });
    expect(onUpdate).toHaveBeenCalledWith(1, { content: "Lives in Leeds" });
    await waitFor(() => expect(screen.queryByLabelText("Memory text")).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Pin fact: Old detail" }));
    expect(onUpdate).toHaveBeenCalledWith(3, { pinned: true });
    fireEvent.click(screen.getByRole("button", { name: "Private: Bank code" }));
    expect(onUpdate).toHaveBeenCalledWith(2, { private: false });
  });

  it("keeps the edit if saving fails, and cancels with Escape without closing the HUD", async () => {
    const closeHud = vi.fn();
    window.addEventListener("keydown", closeHud);
    open(vi.fn().mockRejectedValue(new Error("Disk is full")));
    edit("Lives in Leeds");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Disk is full");
    expect(screen.getByLabelText("Memory text")).toHaveValue("Lives in Leeds");
    fireEvent.keyDown(screen.getByLabelText("Memory text"), { key: "Escape" });
    expect(screen.getByText("Lives in York")).toBeInTheDocument();
    expect(closeHud).not.toHaveBeenCalled();
    window.removeEventListener("keydown", closeHud);
  });
});
