import { useCallback, useEffect, useState } from "react";
import { isTauriRuntime } from "../lib/client";
import type { UpdateStatus } from "../lib/types";

export interface UseUpdaterResult {
  status: UpdateStatus | null;
  check: () => void;
  install: () => void;
}

/** Follows the desktop shell's update status; `onOpen` runs when the menu asks to show updates. */
export function useUpdater(onOpen: () => void): UseUpdaterResult {
  const [status, setStatus] = useState<UpdateStatus | null>(null);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let active = true;
    const cleanups: Array<() => void> = [];
    const subscribe = async () => {
      const { listen } = await import("@tauri-apps/api/event");
      const { invoke } = await import("@tauri-apps/api/core");
      const unlisteners = await Promise.all([
        listen<UpdateStatus>("update_status", (event) => setStatus(event.payload)),
        listen("open_updates", onOpen),
      ]);
      if (!active) {
        unlisteners.forEach((unlisten) => unlisten());
        return;
      }
      cleanups.push(...unlisteners);
      const current = await invoke<UpdateStatus>("get_update_status");
      if (active) {
        setStatus(current);
      }
    };
    void subscribe();
    return () => {
      active = false;
      cleanups.forEach((cleanup) => cleanup());
    };
  }, [onOpen]);

  const call = useCallback((command: string) => {
    void import("@tauri-apps/api/core").then(({ invoke }) => invoke(command));
  }, []);
  const check = useCallback(() => call("check_for_update"), [call]);
  const install = useCallback(() => call("install_update"), [call]);
  return { status, check, install };
}
