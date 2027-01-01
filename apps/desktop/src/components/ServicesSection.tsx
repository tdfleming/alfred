import { useState } from "react";
import type { ServiceActions, ServiceCheck, ServiceKind, ServiceState } from "../lib/types";
import { BUTTON_CLASS } from "./settingsStyles";

const NAMES: Record<ServiceKind, string> = { mail: "Apple Mail", calendar: "Apple Calendar" };

/** Shows what is used for mail and calendar now, and checks that Apple's apps can be used. */
export function ServicesSection({
  services,
  actions,
  hiddenCalendars,
  onHideCalendars,
}: {
  services: Record<ServiceKind, ServiceState> | null;
  actions: ServiceActions;
  hiddenCalendars: string[];
  onHideCalendars: (ids: string[]) => Promise<void>;
}) {
  const [checks, setChecks] = useState<Partial<Record<ServiceKind, ServiceCheck>>>({});
  const [busy, setBusy] = useState<ServiceKind | "calendars" | null>(null);

  if (!services) {
    return null;
  }

  const check = async (kind: ServiceKind) => {
    setBusy(kind);
    try {
      const result = await actions.check(kind);
      setChecks((prev) => ({ ...prev, [kind]: result }));
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setChecks((prev) => ({ ...prev, [kind]: { ok: false, message } }));
    } finally {
      setBusy(null);
    }
  };

  const toggle = async (id: string) => {
    setBusy("calendars");
    try {
      await onHideCalendars(
        hiddenCalendars.includes(id)
          ? hiddenCalendars.filter((item) => item !== id)
          : [...hiddenCalendars, id],
      );
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="space-y-3 text-xs leading-relaxed text-slate-300">
      {(["mail", "calendar"] as const).map((kind) => {
        const service = services[kind];
        const result = checks[kind];
        return (
          <div key={kind} className="rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2">
            <p>
              {kind === "mail" ? "Mail" : "Calendar"} in use now:{" "}
              <strong className="text-slate-100">{service.label}</strong>
              {service.using.startsWith("mcp:") && !service.connected && (
                <span className="text-amber-300">
                  {" "}
                  (not connected, so Alfred will say so and use nothing else)
                </span>
              )}
            </p>
            {service.using === "apple" && (
              <>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => void check(kind)}
                  className={`${BUTTON_CLASS} mt-2`}
                >
                  {busy === kind ? "Checking…" : `Check ${NAMES[kind]}`}
                </button>
                <p className="mt-1 text-[11px] text-slate-400">
                  {kind === "mail" ? "This opens Mail. " : ""}The first time, macOS asks whether
                  Alfred may use it.
                </p>
              </>
            )}
            {result && (
              <p role="status" className={`mt-1 ${result.ok ? "text-emerald-300" : "text-rose-300"}`}>
                {result.message}
              </p>
            )}
            {result?.calendars && result.calendars.length > 0 && (
              <fieldset className="mt-2" disabled={busy !== null}>
                <legend className="text-slate-200">Calendars Alfred can see</legend>
                {result.calendars.map(({ id, name, account }) => (
                  <label key={id} className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={!hiddenCalendars.includes(id)}
                      onChange={() => void toggle(id)}
                    />
                    <span>
                      {name} <span className="text-slate-500">{account}</span>
                    </span>
                  </label>
                ))}
              </fieldset>
            )}
          </div>
        );
      })}
    </div>
  );
}
