import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SearchResults } from "../lib/types";
import { ChatsTab, type ChatsTabProps } from "./ChatsTab";

const DATE = "2026-05-04T10:00:00Z";
const FOUND: SearchResults = {
  chats: [{ id: "s2", title: "Heating", date: DATE, snippet: "a heat \u0002pump\u0003 it is" }],
  memories: [{ id: "4", title: "", date: DATE, snippet: "Has a \u0002pump\u0003" }],
  notes: [{ id: "Quotes.md", title: "Quotes", date: DATE, snippet: "\u0002Pump\u0003 $900" }],
};

function open(overrides: Partial<ChatsTabProps> = {}) {
  const props: ChatsTabProps = {
    sessions: [
      { id: "s1", title: "Trip", created_at: DATE, updated_at: DATE, message_count: 2, pinned: true },
    ],
    activeSessionId: null,
    busy: false,
    onRefresh: vi.fn(),
    onSelect: vi.fn(),
    onDelete: vi.fn(),
    actions: {
      search: vi.fn().mockResolvedValue(FOUND),
      updateChat: vi.fn().mockResolvedValue(undefined),
      openNote: vi.fn().mockResolvedValue(undefined),
      updateMemory: vi.fn(),
    },
    ...overrides,
  };
  render(<ChatsTab {...props} />);
  return props;
}

const search = (value: string) =>
  fireEvent.change(screen.getByRole("searchbox"), { target: { value } });

afterEach(cleanup);

describe("ChatsTab", () => {
  it("searches as you type, highlights matches, and opens chats and notes", async () => {
    const props = open();
    search("pu");
    search("pump");
    const chats = await screen.findByRole("region", { name: "Chats" });
    expect(props.actions.search).toHaveBeenCalledExactlyOnceWith("pump");
    expect(chats.querySelector("mark")).toHaveTextContent("pump");
    expect(chats).toHaveTextContent("a heat pump it is");
    expect(screen.queryByText("Trip")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Heating/ }));
    expect(props.onSelect).toHaveBeenCalledWith("s2");
    fireEvent.click(screen.getByRole("button", { name: /Quotes/ }));
    expect(props.actions.openNote).toHaveBeenCalledWith("Quotes.md");
  });

  it("says when nothing is found or the search fails", async () => {
    const actions = {
      search: vi
        .fn()
        .mockResolvedValueOnce({ chats: [], memories: [], notes: [] })
        .mockRejectedValueOnce(new Error("Alfred is not connected.")),
      updateChat: vi.fn(),
      openNote: vi.fn(),
      updateMemory: vi.fn(),
    };
    open({ actions });
    search("zebra");
    expect(await screen.findByText("Nothing found.")).toBeInTheDocument();
    search("zebras");
    expect(await screen.findByRole("alert")).toHaveTextContent("not connected");
  });

  it("uses Escape to clear the search before it can close the HUD", () => {
    const closeHud = vi.fn();
    window.addEventListener("keydown", closeHud);
    open();
    search("pump");
    fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" });
    expect(screen.getByRole("searchbox")).toHaveValue("");
    expect(closeHud).not.toHaveBeenCalled();
    fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" });
    expect(closeHud).toHaveBeenCalledOnce();
    window.removeEventListener("keydown", closeHud);
  });

  it("renames once, cancels with Escape, and unpins", async () => {
    const { actions } = open();
    const rename = () => fireEvent.click(screen.getByRole("button", { name: "Rename chat: Trip" }));
    const name = () => screen.getByRole("textbox", { name: "Chat name" });
    rename();
    fireEvent.change(name(), { target: { value: "Lost" } });
    fireEvent.keyDown(name(), { key: "Escape" });
    expect(actions.updateChat).not.toHaveBeenCalled();

    rename();
    fireEvent.change(name(), { target: { value: " Kyoto " } });
    fireEvent.keyDown(name(), { key: "Enter" });
    expect(actions.updateChat).toHaveBeenCalledExactlyOnceWith("s1", { title: "Kyoto" });

    const pin = screen.getByRole("button", { name: "Pin chat: Trip" });
    expect(pin).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(pin);
    await waitFor(() => expect(actions.updateChat).toHaveBeenLastCalledWith("s1", { pinned: false }));
  });
});
