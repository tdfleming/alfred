import { useCallback, useState, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { ActionLogEntry, MemoryFact } from "../lib/types";

/** Alfred's saved memories and activity log. */
export function useActivity(
  clientRef: RefObject<AlfredClient | null>,
  setLastError: (message: string | null) => void,
) {
  const [memories, setMemories] = useState<MemoryFact[]>([]);
  const [logs, setLogs] = useState<ActionLogEntry[]>([]);

  const refreshMemory = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getMemory();
      setMemories(res.memories);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [clientRef, setLastError]);

  const deleteMemory = useCallback(async (factId: number) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      await client.deleteMemory(factId);
      setMemories((prev) => prev.filter((item) => item.id !== factId));
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [clientRef, setLastError]);

  const refreshLogs = useCallback(async (limit = 100) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getLogs(limit);
      setLogs(res.logs);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [clientRef, setLastError]);

  return {
    memories,
    logs,
    refreshMemory,
    deleteMemory,
    refreshLogs,
  };
}
