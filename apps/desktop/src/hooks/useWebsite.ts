import { useCallback, useEffect, useState, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { WebsiteStatus } from "../lib/types";

/** The browser window Alfred has open, if any. The setter is for live updates. */
export function useWebsite(
  clientRef: RefObject<AlfredClient | null>,
  connected: boolean,
  onError: (message: string) => void,
) {
  const [website, setWebsite] = useState<WebsiteStatus | null>(null);

  useEffect(() => {
    if (!connected) {
      // The window closes with the backend.
      setWebsite(null);
      return;
    }
    void clientRef.current?.getWebsite().then(setWebsite, () => {
      // Live updates will still arrive.
    });
  }, [clientRef, connected]);

  const changeWebsite = useCallback(
    async (action: "show" | "close") => {
      try {
        const client = clientRef.current;
        if (client) {
          setWebsite(await client.changeWebsite(action));
        }
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      }
    },
    [clientRef, onError],
  );

  return { website, setWebsite, changeWebsite };
}
