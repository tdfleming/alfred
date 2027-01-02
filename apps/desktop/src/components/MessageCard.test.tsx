import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ConfirmRequest } from "../lib/types";
import { ConfirmCard } from "./ConfirmCard";
import { OrbConfirmPopover } from "./OrbConfirmPopover";

const BODY = "Hi Dana,\n\n  Thursday works.\n\nSam";
const request: ConfirmRequest = {
  request_id: "r1",
  tool_name: "mcp_mail_send_email",
  summary: "Send to dana@example.com: Thursday",
  args_redacted: {},
  destructive: false,
  expires_at: Date.now() / 1000 + 600,
  needs_review: true,
  message: {
    kind: "send",
    title: "Send this?",
    button: "Send",
    headline: "Send to dana@example.com: Thursday",
    warnings: ["First time sending to dana@example.com through Alfred."],
    fields: [
      { key: "to", label: "To", kind: "recipients", value: "dana@example.com", editable: true },
      { key: "subject", label: "Subject", kind: "line", value: "Thursday", editable: true },
      { key: "body", label: "Message", kind: "text", value: BODY, editable: true },
      { key: "track_opens", label: "track_opens", kind: "other", value: "true", editable: false },
    ],
  },
};
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

afterEach(cleanup);

describe("MessageCard", () => {
  it("shows everything that will be sent, and sends it unchanged", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard request={request} onResolve={onResolve} />);
    expect(screen.getByLabelText("To")).toHaveValue("dana@example.com");
    expect(screen.getByLabelText("Subject")).toHaveValue("Thursday");
    expect(screen.getByLabelText("Message")).toHaveValue(BODY);
    expect(screen.getByText("track_opens")).toBeInTheDocument();
    expect(screen.getByText(/first time sending/i)).toBeInTheDocument();
    expect(screen.getByText(/10 minutes/)).toBeInTheDocument();
    click("Send");
    expect(onResolve.mock.calls).toEqual([["r1", true]]);
  });

  it("sends only the fields that were changed", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard request={request} onResolve={onResolve} />);
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Friday instead." } });
    fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "Friday" } });
    fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "Thursday" } });
    click("Send with changes");
    expect(onResolve.mock.calls).toEqual([["r1", true, undefined, { body: "Friday instead." }]]);
  });

  it("keeps the changes if they are refused", async () => {
    render(<ConfirmCard request={request} onResolve={vi.fn().mockResolvedValue(undefined)} />);
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "" } });
    click("Send with changes");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Send with changes" })).toBeEnabled(),
    );
    expect(screen.getByLabelText("To")).toHaveValue("");
  });

  it("does not send when refused", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard request={request} onResolve={onResolve} />);
    click("Don't send");
    expect(onResolve.mock.calls).toEqual([["r1", false]]);
  });

  it("words events for saving, and can allow them from now on", () => {
    const onResolve = vi.fn();
    const event: ConfirmRequest = {
      ...request,
      needs_review: false,
      options: [{ id: "always", label: "Always add calendar events" }],
      message: {
        ...request.message!, kind: "event", title: "Add this to your calendar?", button: "Add", warnings: [],
        fields: [
          { key: "title", label: "Title", kind: "line", value: "Dentist", editable: true },
          { key: "starts", label: "Starts", kind: "line", value: "2027-01-05T15:00", editable: true },
        ],
      },
    };
    render(<ConfirmCard request={event} onResolve={onResolve} />);
    expect(screen.getByText("Add this to your calendar?")).toBeInTheDocument();
    expect(screen.getByText(/closes without saving/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Don't save" })).toBeInTheDocument();
    expect(screen.getByText(/Tuesday/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Starts"), { target: { value: "2027-01-06T15:00" } });
    expect(screen.getByText(/Wednesday/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Starts"), { target: { value: "2027-01-05T15:00" } });
    click("Always");
    expect(onResolve).not.toHaveBeenCalled();
    expect(screen.getByText("Always add calendar events, without asking.")).toBeInTheDocument();
    click("Add");
    expect(onResolve.mock.calls).toEqual([["r1", true, "always", undefined]]);
  });

  it("can't be approved from the Orb", () => {
    const onMore = vi.fn();
    render(<OrbConfirmPopover request={request} onResolve={vi.fn()} onMore={onMore} />);
    expect(screen.queryByRole("button", { name: /allow|send/i })).not.toBeInTheDocument();
    click("Review…");
    expect(onMore).toHaveBeenCalled();
  });

  it("shows a website's form, with its choices, and sends back what was changed", () => {
    const onResolve = vi.fn();
    const field = { kind: "line" as const, editable: true };
    const form: ConfirmRequest = {
      ...request,
      tool_name: "fill_in_form",
      message: {
        kind: "form",
        title: "Fill in and send this form?",
        button: "Send",
        headline: "Fill in a form on site.test",
        warnings: ["Nothing is filled in for: Time."],
        fields: [
          { key: "site", label: "Site", kind: "other", value: "https://site.test/book", editable: false },
          { ...field, key: "field-1", label: "Date", value: "2027-01-08" },
          { ...field, key: "field-2", label: "Time (missing)", value: "Choose", options: ["Choose", "19:00"] },
          { ...field, key: "field-3", label: "Offers (already filled in)", value: "on", options: ["on", "off"] },
        ],
      },
    };
    render(<ConfirmCard request={form} onResolve={onResolve} />);
    expect(screen.getByText("https://site.test/book")).toBeInTheDocument();
    expect(screen.getByText(/Friday/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Offers/)).toHaveDisplayValue("Ticked");
    expect(screen.getByText(/without filling it in/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Time/), { target: { value: "19:00" } });
    fireEvent.change(screen.getByLabelText(/Offers/), { target: { value: "off" } });
    click("Send with changes");
    expect(onResolve.mock.calls).toEqual([
      ["r1", true, undefined, { "field-2": "19:00", "field-3": "off" }],
    ]);
  });
});
