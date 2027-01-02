import { useEffect, useState } from "react";
import type { HotkeyAction, HotkeyControls } from "../lib/types";
import { BUTTON_CLASS } from "./settingsStyles";

const ROWS: { action: HotkeyAction; label: string; help: string }[] = [
  {
    action: "listen",
    label: "Listen",
    help: "Talk to Alfred without his name, or interrupt him while he speaks.",
  },
  {
    action: "stop",
    label: "Emergency stop",
    help: "Stops everything Alfred is doing. It can be changed, but not turned off.",
  },
];

const MODIFIER_CODES = /^(Control|Alt|Shift|Meta|OS)(Left|Right)?$|^(CapsLock|Fn)$/;

/** Name pressed keys as the Mac shell reads them, or null while only Option or similar is down. */
export function pressedKeys(event: KeyboardEvent): string | null {
  if (!event.code || MODIFIER_CODES.test(event.code)) {
    return null;
  }
  return [
    event.ctrlKey && "Control",
    event.altKey && "Alt",
    event.shiftKey && "Shift",
    event.metaKey && "Super",
    event.code,
  ]
    .filter(Boolean)
    .join("+");
}

/** Settings section for the keys that work from any app. Changes apply at once. */
export function HotkeysSection({ controls }: { controls: HotkeyControls }) {
  const { hotkeys, trying, result, tryKeys, cancel, turnOffListen } = controls;
  const [choosing, setChoosing] = useState<HotkeyAction | null>(null);

  useEffect(() => {
    if (!choosing) {
      return;
    }
    const choose = (event: KeyboardEvent) => {
      // Before the Settings window sees it, which closes on Escape.
      event.preventDefault();
      event.stopImmediatePropagation();
      const keys = pressedKeys(event);
      if (!keys) {
        return;
      }
      setChoosing(null);
      if (keys !== "Escape") {
        void tryKeys(choosing, keys);
      }
    };
    window.addEventListener("keydown", choose, true);
    return () => window.removeEventListener("keydown", choose, true);
  }, [choosing, tryKeys]);

  // Leaving this section gives up on keys still being tried.
  useEffect(() => () => void cancel(), [cancel]);

  return (
    <div className="space-y-4 text-xs leading-relaxed text-slate-300">
      <p>These work from any app. New keys are saved once you have tried them and they reach Alfred.</p>
      {hotkeys.problem && <p className="text-amber-300">{hotkeys.problem}</p>}
      {ROWS.map(({ action, label, help }) => {
        const busy = choosing === action || trying === action;
        return (
          <section
            key={action}
            aria-label={label}
            className="rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2"
          >
            <div className="flex items-center justify-between gap-3">
              <div>
                <h4 className="font-semibold text-slate-100">{label}</h4>
                <kbd className="font-sans text-sm text-sky-300">{hotkeys[action] ?? "Off"}</kbd>
              </div>
              <div className="flex gap-2">
                {busy ? (
                  <button
                    type="button"
                    className={BUTTON_CLASS}
                    onClick={() => {
                      setChoosing(null);
                      void cancel();
                    }}
                  >
                    Cancel
                  </button>
                ) : (
                  <>
                    {action === "listen" && hotkeys.listen && (
                      <button
                        type="button"
                        disabled={choosing !== null || trying !== null}
                        className={BUTTON_CLASS}
                        onClick={() => void turnOffListen()}
                      >
                        Turn off
                      </button>
                    )}
                    <button
                      type="button"
                      aria-label={`Change ${label}`}
                      disabled={choosing !== null || trying !== null}
                      className={BUTTON_CLASS}
                      onClick={() => setChoosing(action)}
                    >
                      Change
                    </button>
                  </>
                )}
              </div>
            </div>
            <p className="mt-1 text-[11px] text-slate-400">{help}</p>
            {choosing === action && (
              <p role="status" className="mt-1 text-sky-200">
                Press the keys you want. If nothing happens, another app is using them.
              </p>
            )}
            {trying === action && (
              <p role="status" className="mt-1 text-sky-200">
                Press them once more to check that they reach Alfred. He waits 10 seconds.
              </p>
            )}
            {result?.action === action && !busy && (
              <p
                role={result.problem ? "alert" : "status"}
                className={`mt-1 ${result.problem ? "text-rose-300" : "text-emerald-300"}`}
              >
                {result.problem ?? "These keys work and are saved."}
              </p>
            )}
          </section>
        );
      })}
    </div>
  );
}
