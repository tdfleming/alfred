import { useMemo, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { FolderActions, ServiceActions } from "../lib/types";

/** Choosing folders, mail and calendar, and opening files. Actions for Settings throw on failure. */
export function useFolders(
  clientRef: RefObject<AlfredClient | null>,
  onError: (message: string) => void,
): {
  folderActions: FolderActions;
  serviceActions: ServiceActions;
  openFile: (path: string) => Promise<void>;
} {
  return useMemo(() => {
    const client = () => {
      if (!clientRef.current?.hasValidToken) {
        throw new Error("Alfred is not connected yet.");
      }
      return clientRef.current;
    };
    return {
      folderActions: {
        list: async () => (await client().getFolders()).folders,
        add: async () => (await client().addFolder()).folders,
        remove: async (path) => (await client().removeFolder(path)).folders,
      },
      serviceActions: {
        load: () => client().getServices(),
        check: (kind) => client().checkService(kind),
      },
      openFile: async (path) => {
        try {
          if (!(await client().openFile(path)).opened) {
            onError("macOS could not open that file.");
          }
        } catch (err) {
          onError(err instanceof Error ? err.message : String(err));
        }
      },
    };
  }, [clientRef, onError]);
}
