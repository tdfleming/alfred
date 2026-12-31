import { invoke } from "@tauri-apps/api/core";
import { useEffect } from "react";
import { OrbConfirmPopover } from "../components/OrbConfirmPopover";
import { useAlfred } from "../hooks/useAlfred";
import { isTauriRuntime } from "../lib/client";

/** Auto-shown floating confirmation popover positioned adjacent to the Orb. */
export function ConfirmWindow() {
  const { pendingConfirm, resolveConfirm } = useAlfred({
    handleCaptureVisibility: false,
  });
  const isVisible = pendingConfirm !== null;

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    void invoke("set_confirm_popover_visible", { visible: isVisible });
  }, [isVisible]);

  return (
    <div className="h-screen w-screen bg-transparent p-1">
      <OrbConfirmPopover request={pendingConfirm} onResolve={resolveConfirm} />
    </div>
  );
}
