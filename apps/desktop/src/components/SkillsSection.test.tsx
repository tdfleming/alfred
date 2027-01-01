import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SkillInfo, SkillReview } from "../lib/types";
import { SkillsSection } from "./SkillsSection";

const skill = (overrides: Partial<SkillInfo>): SkillInfo => ({
  id: "alfred/tea",
  name: "tea",
  description: "Make tea",
  source: "alfred",
  on: false,
  problem: "",
  changed: [],
  hidden: false,
  ...overrides,
});
const REVIEW: SkillReview = {
  id: "alfred/tea",
  instructions: "Boil the water.",
  files: ["scripts/boil.sh"],
  folder: "/x/tea",
  digest: "abc",
  too_long: false,
};

function open(skills: SkillInfo[], review: Partial<SkillReview> = {}) {
  const actions = {
    refresh: vi.fn().mockResolvedValue(undefined),
    review: vi.fn().mockResolvedValue({ ...REVIEW, ...review }),
    setOn: vi.fn().mockResolvedValue(undefined),
    add: vi.fn().mockResolvedValue("alfred/tea"),
    reveal: vi.fn().mockResolvedValue(undefined),
  };
  render(<SkillsSection skills={skills} actions={actions} />);
  return actions;
}

const click = async (name: string) =>
  fireEvent.click(await screen.findByRole("button", { name }));
const ready = () => vi.waitFor(() => expect(screen.getByRole("button", { name: "Add folder…" })).toBeEnabled());

afterEach(cleanup);

describe("SkillsSection", () => {
  it("turns a skill on only from its review, with what was shown", async () => {
    const actions = open([skill({})]);
    await ready();
    expect(screen.queryByRole("button", { name: /turn on/i })).not.toBeInTheDocument();
    await click("Look at tea");
    expect(await screen.findByText("Boil the water.")).toBeInTheDocument();
    expect(screen.getByText("scripts/boil.sh")).toBeInTheDocument();
    await click("Turn on");
    expect(actions.setOn).toHaveBeenCalledWith("alfred/tea", true, "abc");
  });

  it("explains why a skill is off, and can't turn on a broken one", async () => {
    open(
      [
        skill({ changed: ["SKILL.md", "a", "b", "c"] }),
        skill({ id: "claude/bad", name: "bad", source: "claude", problem: "It is too large." }),
      ],
      { id: "claude/bad", too_long: true },
    );
    await ready();
    expect(screen.getByText(/because it changed: SKILL.md, a, b and 1 more/)).toBeInTheDocument();
    await click("Look at bad");
    expect(await screen.findByText(/longer than Alfred reads/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Turn on" })).not.toBeInTheDocument();
  });

  it("turns off at once, and shows a new skill for review after adding it", async () => {
    const actions = open([skill({ on: true })]);
    await ready();
    await click("Turn off tea");
    expect(actions.setOn).toHaveBeenCalledWith("alfred/tea", false);
    await ready();
    await click("Add folder…");
    expect(await screen.findByLabelText("Instructions")).toHaveTextContent("Boil the water.");
  });

  it("shows what went wrong", async () => {
    const actions = open([skill({})]);
    actions.add.mockRejectedValue(new Error("That folder has no SKILL.md file"));
    await ready();
    await click("Add folder…");
    expect(await screen.findByRole("alert")).toHaveTextContent("no SKILL.md");
  });
});
