import { useEffect, useState } from "react";
import { computeRemainingSeconds, type ResolveConfirm } from "../lib/confirm";
import type { ConfirmRequest, MessageField, OutgoingMessage } from "../lib/types";

const INPUT_CLASS =
  "w-full rounded-md border border-slate-700 bg-slate-950/80 px-2 py-1 text-xs text-slate-100 outline-none focus:border-sky-400";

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

/** Shows exactly what will be sent, and lets the user change it first. */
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
  const [seconds, setSeconds] = useState(() => computeRemainingSeconds(request.expires_at));

  useEffect(() => {
    const timer = setInterval(() => setSeconds(computeRemainingSeconds(request.expires_at)), 1000);
    return () => clearInterval(timer);
  }, [request.expires_at]);

  const change = (field: MessageField, value: string) =>
    setEdits(({ [field.key]: _old, ...others }) =>
      value === field.value ? others : { ...others, [field.key]: value },
    );
  const changed = Object.keys(edits).length > 0;

  const answer = async (approved: boolean) => {
    setSending(true);
    try {
      await (approved && changed
        ? onResolve(request.request_id, true, undefined, edits)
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
        <h4 className="text-xs font-semibold text-slate-100">Send this?</h4>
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
      <div className="mt-2.5 flex items-center justify-end gap-2">
        <span className="mr-auto text-[11px] text-slate-400">
          {seconds > 60
            ? `Closes without sending in ${Math.ceil(seconds / 60)} minutes`
            : `Closes without sending in ${seconds}s`}
        </span>
        <button
          type="button"
          disabled={sending}
          onClick={() => void answer(false)}
          className="rounded-lg border border-slate-700 bg-slate-800/90 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700 disabled:opacity-50"
        >
          Don&apos;t send
        </button>
        <button
          type="button"
          disabled={sending}
          onClick={() => void answer(true)}
          className="rounded-lg bg-emerald-600 px-3 py-1 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-50"
        >
          {changed ? "Send with changes" : "Send"}
        </button>
      </div>
    </div>
  );
}
