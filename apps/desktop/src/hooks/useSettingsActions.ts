import { useCallback, useMemo, type RefObject } from "react";
import type { ApprovalActions } from "../components/ApprovalsSection";
import type { AlfredClient } from "../lib/client";

/** Actions used by the settings screen. They report failures by throwing. */
export function useSettingsActions(
  clientRef: RefObject<AlfredClient | null>,
) {
  const requireClient = useCallback((): AlfredClient => {
    const client = clientRef.current;
    if (!client?.hasValidToken) {
      throw new Error("Alfred is not connected yet.");
    }
    return client;
  }, [clientRef]);
  const approvals = useMemo<ApprovalActions>(
    () => ({
      load: async () => requireClient().getApprovals(),
      add: async (toolName, effect) => {
        await requireClient().addApprovalRule(toolName, effect);
      },
      remove: async (ruleId) => {
        await requireClient().deleteApprovalRule(ruleId);
      },
    }),
    [requireClient],
  );
  const loadSettings = useCallback(async () => requireClient().getSettings(), [requireClient]);
  const saveSettings = useCallback(
    async (changes: Record<string, unknown>) => requireClient().updateSettings(changes),
    [requireClient],
  );
  const previewVoice = useCallback(
    async (sample: { voice?: string; speed?: number }) => {
      await requireClient().previewVoice(sample);
    },
    [requireClient],
  );
  const testModel = useCallback(
    async (baseUrl: string, model: string, apiKey: string) =>
      requireClient().testModel(baseUrl, model, apiKey),
    [requireClient],
  );

  return {
    approvals,
    loadSettings,
    saveSettings,
    previewVoice,
    testModel,
  };
}
