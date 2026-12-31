import { invoke } from "@tauri-apps/api/core";
import { useEffect } from "react";
import { isTauriRuntime } from "./lib/client";
import { ConfirmWindow } from "./windows/ConfirmWindow";
import { OrbWindow } from "./windows/OrbWindow";

type ViewMode = "orb" | "confirm" | "hud";

function resolveViewMode(): ViewMode {
  if (typeof window === "undefined") {
    return "orb";
  }
  const view = new URLSearchParams(window.location.search).get("view");
  if (view === "confirm" || view === "hud" || view === "orb") {
    return view;
  }
  return "orb";
}

function HudPlaceholder() {
  const collapseToOrb = () => {
    if (isTauriRuntime()) {
      void invoke("set_window_mode", { mode: "orb" });
    }
  };

  return (
    <main className="flex h-screen w-screen flex-col items-center justify-center bg-slate-950 text-slate-100">
      <div className="rounded-2xl border border-slate-800 bg-slate-900/80 p-6 text-center shadow-xl">
        <h1 className="text-lg font-semibold tracking-wide">Alfred HUD</h1>
        <p className="mt-1 text-sm text-slate-400">
          Expanded HUD view is ready for Stage 5c integration.
        </p>
        <button
          type="button"
          onClick={collapseToOrb}
          className="mt-4 rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
        >
          Collapse to Orb
        </button>
      </div>
    </main>
  );
}

/** Routes the Tauri webview to the Orb, Confirm Popover, or HUD view based on ?view=. */
export function App() {
  const view = resolveViewMode();

  useEffect(() => {
    if (typeof document === "undefined") {
      return;
    }
    const isTransparent = view === "orb" || view === "confirm";
    document.documentElement.dataset.view = view;
    document.documentElement.style.background = isTransparent ? "transparent" : "";
    document.body.style.background = isTransparent ? "transparent" : "";
  }, [view]);

  if (view === "confirm") {
    return <ConfirmWindow />;
  }
  if (view === "hud") {
    return <HudPlaceholder />;
  }
  return <OrbWindow />;
}

export default App;
