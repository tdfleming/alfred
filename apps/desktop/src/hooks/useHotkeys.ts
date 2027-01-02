import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { useCallback, useEffect, useMemo, useState } from "react";
import type { HotkeyAction, HotkeyControls, Hotkeys, HotkeyTrialResult } from "../lib/types";
import { isTauriRuntime } from "../lib/client";

const STANDARD: Hotkeys = { listen: "⌥Space", stop: "⌃⌥Q", problem: null };

/** The keys that work from any app. The Mac shell owns them, so this needs no sidecar. */
export function useHotkeys(): HotkeyControls {
  const [hotkeys, setHotkeys] = useState(STANDARD);
  const [trying, setTrying] = useState<HotkeyAction | null>(null);
  const [result, setResult] = useState<HotkeyTrialResult | null>(null);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let active = true;
    const unlisteners: UnlistenFn[] = [];
    const start = async () => {
      unlisteners.push(
        await listen<Hotkeys>("hotkeys_changed", (ev) => active && setHotkeys(ev.payload)),
        await listen<HotkeyTrialResult>("hotkey_trial", (ev) => {
          if (!active) return;
          setTrying(null);
          setResult(ev.payload);
        }),
      );
      const current = await invoke<Hotkeys | undefined>("get_hotkeys");
      if (active && current) setHotkeys(current);
      if (!active) unlisteners.forEach((stop) => stop());
    };
    start().catch((err) => console.error("Could not read hotkeys", err));
    return () => {
      active = false;
      unlisteners.forEach((stop) => stop());
    };
  }, []);

  const attempt = useCallback(async (action: HotkeyAction, work: () => Promise<unknown>) => {
    setResult(null);
    try {
      await work();
    } catch (err) {
      setTrying(null);
      setResult({ action, problem: err instanceof Error ? err.message : String(err) });
    }
  }, []);

  const tryKeys = useCallback(
    (action: HotkeyAction, keys: string) => {
      setTrying(action);
      return attempt(action, () => invoke("try_hotkey", { action, keys }));
    },
    [attempt],
  );
  const cancel = useCallback(async () => {
    setTrying(null);
    await invoke("cancel_hotkey_trial").catch(() => {}); // It ends by itself soon.
  }, []);
  const turnOffListen = useCallback(
    () => attempt("listen", () => invoke("turn_off_listen_hotkey")),
    [attempt],
  );

  return useMemo(
    () => ({ hotkeys, trying, result, tryKeys, cancel, turnOffListen }),
    [hotkeys, trying, result, tryKeys, cancel, turnOffListen],
  );
}
