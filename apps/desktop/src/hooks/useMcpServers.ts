import { useCallback, useState, type RefObject } from "react";
import type { AlfredClient } from "../lib/client";
import type { MCPServerPatch, MCPServerStatus, MCPServerUpsertPayload } from "../lib/types";

/** Configured MCP servers, and changes to them. */
export function useMcpServers(
  clientRef: RefObject<AlfredClient | null>,
  setLastError: (message: string | null) => void,
) {
  const [mcpServers, setMcpServers] = useState<MCPServerStatus[]>([]);

  const refreshMcpServers = useCallback(async () => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      return;
    }
    try {
      const res = await client.getMcpServers();
      setMcpServers(res.servers);
    } catch (err) {
      setLastError(err instanceof Error ? err.message : String(err));
    }
  }, [clientRef, setLastError]);

  const addMcpServers = useCallback(async (payload: MCPServerUpsertPayload) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.addMcpServers(payload);
    setMcpServers(res.servers);
  }, [clientRef, setLastError]);

  const reloadMcpServer = useCallback(async (name: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    const res = await client.reloadMcpServer(name);
    setMcpServers((prev) =>
      prev.map((item) => (item.name === name ? res.server : item)),
    );
  }, [clientRef, setLastError]);

  const updateMcpServer = useCallback(
    async (
      name: string,
      patch: MCPServerPatch,
    ) => {
      const client = clientRef.current;
      if (!client || !client.hasValidToken) {
        throw new Error("Sidecar is offline.");
      }
      const res = await client.updateMcpServer(name, patch);
      setMcpServers((prev) =>
        prev.map((item) => (item.name === name ? res.server : item)),
      );
    },
    [clientRef, setLastError],
  );

  const deleteMcpServer = useCallback(async (name: string) => {
    const client = clientRef.current;
    if (!client || !client.hasValidToken) {
      throw new Error("Sidecar is offline.");
    }
    await client.deleteMcpServer(name);
    setMcpServers((prev) => prev.filter((item) => item.name !== name));
  }, [clientRef, setLastError]);

  return {
    mcpServers,
    refreshMcpServers,
    addMcpServers,
    reloadMcpServer,
    updateMcpServer,
    deleteMcpServer,
  };
}
