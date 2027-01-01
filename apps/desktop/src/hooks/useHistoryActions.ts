import { useMemo, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { HistoryActions } from "../lib/types";

/** Searching, and changing chats and memories. Errors go to the caller, to show beside the action. */
export function useHistoryActions(
  clientRef: RefObject<AlfredClient | null>,
  refreshSessions: () => Promise<void>,
  refreshMemory: () => Promise<void>,
): HistoryActions {
  return useMemo(() => {
    const client = () => {
      if (!clientRef.current?.hasValidToken) {
        throw new Error("Alfred is not connected.");
      }
      return clientRef.current;
    };
    return {
      search: async (text) => client().searchHistory(text),
      updateChat: async (sessionId, patch) => {
        await client().updateSession(sessionId, patch);
        await refreshSessions();
      },
      openNote: async (name) => {
        await client().openNote(name);
      },
      updateMemory: async (factId, patch) => {
        await client().updateMemory(factId, patch);
        await refreshMemory();
      },
    };
  }, [clientRef, refreshSessions, refreshMemory]);
}
