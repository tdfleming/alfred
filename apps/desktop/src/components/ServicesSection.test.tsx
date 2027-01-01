import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ServiceKind, ServiceState } from "../lib/types";
import { ServicesSection } from "./ServicesSection";

const apple = (label: string): ServiceState => ({ using: "apple", label, connected: true, options: [] });
const SERVICES: Record<ServiceKind, ServiceState> = {
  mail: { using: "mcp:hyperbox", label: "hyperbox", connected: true, options: [] },
  calendar: apple("Apple Calendar"),
};

function show(services = SERVICES, hiddenCalendars: string[] = []) {
  const check = vi.fn();
  const onHideCalendars = vi.fn().mockResolvedValue(undefined);
  render(
    <ServicesSection
      services={services}
      actions={{ load: vi.fn(), check }}
      hiddenCalendars={hiddenCalendars}
      onHideCalendars={onHideCalendars}
    />,
  );
  return { check, onHideCalendars };
}

afterEach(cleanup);

describe("ServicesSection", () => {
  it("shows what is in use, and offers to check only Apple's apps", () => {
    show();
    expect(screen.getByText("hyperbox")).toBeInTheDocument();
    expect(screen.queryByText(/not connected/)).not.toBeInTheDocument();
    expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual([
      "Check Apple Calendar",
    ]);
  });

  it("says when the chosen server is not connected", () => {
    show({ ...SERVICES, mail: { ...SERVICES.mail, connected: false } });
    expect(screen.getByText(/not connected/)).toBeInTheDocument();
  });

  it("lists calendars after a check, and hides the ones turned off", async () => {
    const { check, onHideCalendars } = show(SERVICES, ["work"]);
    check.mockResolvedValue({
      ok: true,
      message: "Working, with 2 calendars.",
      calendars: [
        { id: "home", name: "Home", account: "iCloud" },
        { id: "work", name: "Work", account: "Exchange" },
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: "Check Apple Calendar" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Working, with 2 calendars.");
    expect(check).toHaveBeenCalledWith("calendar");
    expect(screen.getByLabelText(/Work/)).not.toBeChecked();

    fireEvent.click(screen.getByLabelText(/Home/));
    await waitFor(() => expect(onHideCalendars).toHaveBeenCalledWith(["work", "home"]));
    await waitFor(() => expect(screen.getByLabelText(/Work/)).toBeEnabled());
    fireEvent.click(screen.getByLabelText(/Work/));
    await waitFor(() => expect(onHideCalendars).toHaveBeenLastCalledWith([]));
  });

  it("shows why a check failed", async () => {
    const { check } = show({ ...SERVICES, mail: apple("Apple Mail") });
    check.mockRejectedValue(new Error("macOS did not allow it."));
    fireEvent.click(screen.getByRole("button", { name: "Check Apple Mail" }));
    expect(await screen.findByRole("status")).toHaveTextContent("macOS did not allow it.");
  });
});
