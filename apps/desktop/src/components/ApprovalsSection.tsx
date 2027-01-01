import { useCallback, useEffect, useState } from "react";
import type { ApprovalRule, ApprovalsResponse } from "../lib/types";
import { BUTTON_CLASS, INPUT_CLASS } from "./settingsStyles";

export interface ApprovalActions {
  load: () => Promise<ApprovalsResponse>;
  add: (toolName: string, effect: "ask" | "deny") => Promise<void>;
  remove: (ruleId: number) => Promise<void>;
}

const EFFECTS: Record<ApprovalRule["effect"], { label: string; className: string }> = {
  allow: { label: "Always allowed", className: "text-emerald-300" },
  ask: { label: "Always asks", className: "text-amber-300" },
  deny: { label: "Never allowed", className: "text-rose-300" },
};

function describeUse(rule: ApprovalRule): string {
  if (!rule.last_used_at) {
    return "Not used yet";
  }
  const times = rule.use_count === 1 ? "once" : `${rule.use_count} times`;
  return `Used ${times}, last on ${new Date(rule.last_used_at).toLocaleDateString()}`;
}

/** Settings section listing saved approval rules. Changes apply at once, without Save. */
export function ApprovalsSection({ actions }: { actions: ApprovalActions }) {
  const { load, add, remove } = actions;
  const [data, setData] = useState<ApprovalsResponse | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [tool, setTool] = useState("");
  const [effect, setEffect] = useState<"ask" | "deny">("ask");

  const run = useCallback(
    async (change?: () => Promise<void>) => {
      setBusy(true);
      setFailure(null);
      try {
        await change?.();
        setData(await load());
      } catch (err) {
        setFailure(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
    },
    [load],
  );

  useEffect(() => {
    void run();
  }, [run]);

  return (
    <div className="space-y-4 text-xs leading-relaxed text-slate-300">
      <p>
        When Alfred asks for approval, you can choose to always allow that action. Those choices are
        listed here. Changes on this page apply right away.
      </p>
      {failure && (
        <p role="alert" className="text-rose-300">
          {failure}
        </p>
      )}
      {!data && !failure && <p className="text-slate-400">Loading…</p>}
      {data?.rules.length === 0 && <p className="text-slate-400">No saved rules.</p>}
      {data && data.rules.length > 0 && (
        <ul aria-label="Saved rules" className="space-y-2">
          {data.rules.map((rule) => (
            <li
              key={rule.id}
              className="flex items-start justify-between gap-3 rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2"
            >
              <div className="min-w-0">
                <p className={`text-[11px] font-semibold ${EFFECTS[rule.effect].className}`}>
                  {EFFECTS[rule.effect].label}
                </p>
                <p className="break-words text-slate-100 first-letter:uppercase">{rule.label}</p>
                <p className="text-[11px] text-slate-400">{describeUse(rule)}</p>
              </div>
              <button
                type="button"
                aria-label={`Remove rule: ${rule.label}`}
                disabled={busy}
                onClick={() => void run(() => remove(rule.id))}
                className={BUTTON_CLASS}
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}

      {data && (
        <form
          aria-label="Restrict a tool"
          onSubmit={(event) => {
            event.preventDefault();
            void run(async () => {
              await add(tool, effect);
              setTool("");
            });
          }}
        >
          <h4 className="font-semibold text-slate-100">Restrict a tool</h4>
          <div className="mt-1 flex gap-2">
            <select
              aria-label="Tool"
              value={tool}
              onChange={(event) => setTool(event.target.value)}
              className={INPUT_CLASS}
            >
              <option value="">Choose a tool…</option>
              {data.tools.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
            <select
              aria-label="Restriction"
              value={effect}
              onChange={(event) => setEffect(event.target.value === "deny" ? "deny" : "ask")}
              className={INPUT_CLASS}
            >
              <option value="ask">Always ask</option>
              <option value="deny">Never allow</option>
            </select>
            <button type="submit" disabled={busy || !tool} className={BUTTON_CLASS}>
              Add
            </button>
          </div>
          <p className="mt-1 text-[11px] text-slate-400">
            A restriction overrides anything you have allowed for that tool.
          </p>
        </form>
      )}

      <p className="text-[11px] text-slate-400">
        Approvals for a single chat are not listed. They end when Alfred restarts.
      </p>
    </div>
  );
}
