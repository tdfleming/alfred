import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FoldersSection } from "./FoldersSection";

const HOME = { path: "/Users/me/Home", problem: "" };
const OLD = { path: "/Volumes/Old", problem: "This folder can't be found." };

function open(modelHost: string | null = null) {
  const actions = {
    list: vi.fn().mockResolvedValue([HOME]),
    add: vi.fn().mockResolvedValue([HOME, OLD]),
    remove: vi.fn().mockResolvedValue([]),
  };
  render(<FoldersSection actions={actions} modelHost={modelHost} />);
  return actions;
}

afterEach(cleanup);

describe("FoldersSection", () => {
  it("adds and removes folders, showing why one can't be searched", async () => {
    const actions = open();
    expect(await screen.findByText(HOME.path)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add folder…" }));
    expect(await screen.findByText(OLD.problem)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: `Remove ${HOME.path}` }));
    expect(await screen.findByText(/no folders yet/i)).toBeInTheDocument();
    expect(actions.remove).toHaveBeenCalledWith(HOME.path);
  });

  it("says where passages go only if the model is not on this Mac", async () => {
    open("models.example.com");
    expect(await screen.findByText("models.example.com")).toBeInTheDocument();
    cleanup();
    open();
    await screen.findByText(HOME.path);
    expect(screen.queryByText(/sent to your model server/)).not.toBeInTheDocument();
  });

  it("shows why a folder was refused", async () => {
    const actions = open();
    await screen.findByText(HOME.path);
    actions.add.mockRejectedValue(new Error("is too broad"));
    fireEvent.click(screen.getByRole("button", { name: "Add folder…" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("is too broad");
  });
});
