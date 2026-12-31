import { useEffect } from "react";
import { ConfirmWindow } from "./windows/ConfirmWindow";
import { HudWindow } from "./windows/HudWindow";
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
    return <HudWindow />;
  }
  return <OrbWindow />;
}

export default App;
