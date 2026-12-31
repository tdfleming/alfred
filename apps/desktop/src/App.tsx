import { Component, type ErrorInfo, type ReactNode, useEffect } from "react";
import { ConfirmWindow } from "./windows/ConfirmWindow";
import { HudWindow } from "./windows/HudWindow";
import { OrbWindow } from "./windows/OrbWindow";

type ViewMode = "orb" | "confirm" | "hud";

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

class AppErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("[alfred] Uncaught render error:", error, info.componentStack);
  }

  render(): ReactNode {
    if (this.state.error) {
      return (
        <div className="flex h-screen w-screen flex-col items-center justify-center gap-3 bg-slate-950 p-4 text-center text-slate-100">
          <p className="text-sm font-semibold text-rose-300">Alfred hit a UI error</p>
          <p className="max-w-md break-words rounded-lg border border-slate-800 bg-slate-900/80 px-3 py-2 font-mono text-xs text-slate-300">
            {this.state.error.message || String(this.state.error)}
          </p>
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-100 hover:bg-slate-700"
          >
            Reload
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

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

  let content: ReactNode;
  if (view === "confirm") {
    content = <ConfirmWindow />;
  } else if (view === "hud") {
    content = <HudWindow />;
  } else {
    content = <OrbWindow />;
  }

  return <AppErrorBoundary>{content}</AppErrorBoundary>;
}

export default App;
