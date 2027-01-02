import { useEffect, useState } from "react";
import { computeRemainingSeconds, type ResolveConfirm } from "../lib/confirm";
import type { ConfirmOption, ConfirmRequest, MessageField, OutgoingMessage } from "../lib/types";

const INPUT_CLASS =
  "w-full rounded-md border border-slate-700 bg-slate-950/80 px-2 py-1 text-xs text-slate-100 outline-none focus:border-sky-400";

/** Names the day of a date like 2027-01-05T15:00, since a wrong day is easy to miss. */
function dayOf(value: string): string {
  const match = /^\s*(\d{4})-(\d{2})-(\d{2})(?!\d)/.exec(value);
  if (!match) {
    return "";
  }
  const [year, month, day] = match.slice(1).map(Number);
  const date = new Date(year, month - 1, day);
  return date.getMonth() === month - 1
    ? date.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" })
    : "";
}

function Field({
  field,
  value,
  onChange,
}: {
  field: MessageField;
  value: string;
  onChange: (value: string) => void;
}) {
  const id = `message-${field.key}`;
  const day =
    field.label === "Starts" || field.label === "Ends" || field.key.startsWith("field-")
      ? dayOf(value)
      : "";
  if (!field.editable) {
    return (
      <div>
        <p className="text-[11px] text-slate-400">{field.label}</p>
        <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] text-slate-200">
          {field.value}
        </pre>
      </div>
    );
  }
  if (field.options?.length) {
    const tick = field.options.join() === "on,off";
    return (
      <div>
        <label htmlFor={id} className="text-[11px] text-slate-400">
          {field.label}
        </label>
        <select
          id={id}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          className={INPUT_CLASS}
        >
          {!field.options.includes(value) && <option value={value}>{value}</option>}
          {[...new Set(field.options)].map((option) => (
            <option key={option} value={option}>
              {tick ? (option === "on" ? "Ticked" : "Not ticked") : option}
            </option>
          ))}
        </select>
      </div>
    );
  }
  // A single-line box would silently drop line breaks, so what is shown would not be what is sent.
  const rows =
    field.kind === "text"
      ? Math.min(12, Math.max(4, value.split("\n").length + 1))
      : value.split("\n").length;
  return (
    <div>
      <label htmlFor={id} className="text-[11px] text-slate-400">
        {field.label}
      </label>
      {day && <span className="ml-2 text-[11px] font-medium text-slate-200">{day}</span>}
      <textarea
        id={id}
        rows={rows}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className={`${INPUT_CLASS} ${field.kind === "text" ? "resize-y leading-relaxed" : "resize-none"}`}
      />
    </div>
  );
}

/** Shows exactly what will be sent or saved, and lets the user change it first. */
export function MessageCard({
  request,
  message,
  onResolve,
}: {
  request: ConfirmRequest;
  message: OutgoingMessage;
  onResolve: ResolveConfirm;
}) {
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [chosen, setChosen] = useState<ConfirmOption | null>(null);
  const [seconds, setSeconds] = useState(() => computeRemainingSeconds(request.expires_at));

  useEffect(() => {
    const timer = setInterval(() => setSeconds(computeRemainingSeconds(request.expires_at)), 1000);
    return () => clearInterval(timer);
  }, [request.expires_at]);

  const change = (field: MessageField, value: string) =>
    setEdits(({ [field.key]: _old, ...others }) =>
      value === field.value ? others : { ...others, [field.key]: value },
    );
  const verb = { send: "sending", draft: "saving", event: "saving", form: "filling it in" }[
    message.kind
  ];
  const changed = Object.keys(edits).length > 0;

  const answer = async (approved: boolean) => {
    setSending(true);
    try {
      await (approved && (changed || chosen)
        ? onResolve(request.request_id, true, chosen?.id, changed ? edits : undefined)
        : onResolve(request.request_id, approved));
    } finally {
      // Still here only if the change was refused, so let the user correct it.
      setSending(false);
    }
  };

  return (
    <div
      role="region"
      aria-label={`Confirm ${request.tool_name}`}
      className="flex max-h-[60vh] flex-col rounded-xl border border-amber-400/50 bg-amber-950/25 p-3 shadow-lg backdrop-blur-md"
    >
      <div className="flex items-baseline justify-between gap-2">
        <h4 className="text-xs font-semibold text-slate-100">{message.title}</h4>
        <span className="truncate font-mono text-[11px] text-slate-400">{request.tool_name}</span>
      </div>
      <div className="mt-2 min-h-0 space-y-2 overflow-y-auto pr-1">
        {request.note && <p className="text-xs font-medium text-amber-200">{request.note}</p>}
        {message.warnings.map((warning) => (
          <p key={warning} className="break-words text-xs text-amber-200">
            <span aria-hidden="true">⚠ </span>
            {warning}
          </p>
        ))}
        {message.fields.map((field) => (
          <Field
            key={field.key}
            field={field}
            value={edits[field.key] ?? field.value}
            onChange={(value) => change(field, value)}
          />
        ))}
      </div>
      {chosen && (
        <p className="mt-2 break-words text-xs text-amber-100">{chosen.label}, without asking.</p>
      )}
      <div className="mt-2.5 flex flex-wrap items-center justify-end gap-2">
        <span className="mr-auto text-[11px] text-slate-400">
          {seconds > 60
            ? `Closes without ${verb} in ${Math.ceil(seconds / 60)} minutes`
            : `Closes without ${verb} in ${seconds}s`}
        </span>
        <button
          type="button"
          disabled={sending}
          onClick={() => void answer(false)}
          className="rounded-lg border border-slate-700 bg-slate-800/90 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700 disabled:opacity-50"
        >
          {message.kind === "send" ? "Don't send" : message.kind === "form" ? "No" : "Don't save"}
        </button>
        {request.options?.map((option) => (
          <button
            key={option.id}
            type="button"
            disabled={sending}
            aria-pressed={chosen?.id === option.id}
            onClick={() => setChosen((prev) => (prev?.id === option.id ? null : option))}
            className={`rounded-lg border px-3 py-1 text-xs font-medium transition disabled:opacity-50 ${
              chosen?.id === option.id
                ? "border-amber-300 bg-amber-900/50 text-amber-100"
                : "border-slate-700 bg-slate-800/90 text-slate-200 hover:bg-slate-700"
            }`}
          >
            {option.id === "chat" ? "For this chat" : "Always"}
          </button>
        ))}
        <button
          type="button"
          disabled={sending}
          onClick={() => void answer(true)}
          className="rounded-lg bg-emerald-600 px-3 py-1 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-50"
        >
          {message.button}
          {changed && " with changes"}
        </button>
      </div>
    </div>
  );
}
