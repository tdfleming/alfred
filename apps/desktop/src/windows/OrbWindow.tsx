import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import type { KeyboardEvent, PointerEvent } from "react";
import { useRef } from "react";
import { OrbCanvas } from "../components/OrbCanvas";
import { useAlfred } from "../hooks/useAlfred";
import { isTauriRuntime } from "../lib/client";

const DRAG_THRESHOLD_PX = 4;

/** Frameless transparent floating Orb window; drag to reposition, click to open Full HUD. */
export function OrbWindow() {
  const { state, audioLevel, sidecarError, codingJobs } = useAlfred({
    handleCaptureVisibility: true,
  });
  const dragOriginRef = useRef<{ x: number; y: number; dragged: boolean } | null>(null);

  const openHud = () => {
    if (isTauriRuntime()) {
      void invoke("set_window_mode", { mode: "hud" });
    }
  };

  const handlePointerDown = (e: PointerEvent<HTMLButtonElement>) => {
    if (e.button !== 0) {
      return;
    }
    dragOriginRef.current = { x: e.clientX, y: e.clientY, dragged: false };
  };

  const handlePointerMove = (e: PointerEvent<HTMLButtonElement>) => {
    const origin = dragOriginRef.current;
    if (!origin || origin.dragged) {
      return;
    }
    const dist = Math.hypot(e.clientX - origin.x, e.clientY - origin.y);
    if (dist >= DRAG_THRESHOLD_PX) {
      origin.dragged = true;
      if (isTauriRuntime()) {
        void getCurrentWindow().startDragging();
      }
    }
  };

  const handlePointerUp = (e: PointerEvent<HTMLButtonElement>) => {
    const origin = dragOriginRef.current;
    dragOriginRef.current = null;
    if (e.button === 0 && origin && !origin.dragged) {
      openHud();
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openHud();
    }
  };

  const waiting = codingJobs.some((job) => job.status === "running" && job.request);
  const title = waiting
    ? "A coding agent is waiting for your answer. Click to open the HUD."
    : sidecarError
    ? `Alfred (${state}): ${sidecarError}`
    : `Alfred (${state}) — Click to open HUD`;

  return (
    <div className="flex h-screen w-screen select-none items-center justify-center bg-transparent">
      <button
        type="button"
        title={title}
        aria-label={title}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={() => {
          dragOriginRef.current = null;
        }}
        onKeyDown={handleKeyDown}
        className="group relative flex h-[112px] w-[112px] cursor-grab items-center justify-center rounded-full bg-transparent p-0 focus:outline-none active:cursor-grabbing"
      >
        <OrbCanvas state={state} audioLevel={audioLevel} size={108} />
        {waiting && (
          <span
            aria-hidden="true"
            className="pointer-events-none absolute right-3 top-3 flex h-5 w-5 items-center justify-center rounded-full bg-amber-400 text-xs font-bold text-slate-950"
          >
            ?
          </span>
        )}
        <span className="pointer-events-none absolute bottom-1 rounded-full bg-slate-950/75 px-2 py-0.5 text-[10px] font-medium tracking-wide text-slate-200 opacity-0 transition group-hover:opacity-100">
          {state === "awaiting_confirmation" ? "Confirm" : state}
        </span>
      </button>
    </div>
  );
}
