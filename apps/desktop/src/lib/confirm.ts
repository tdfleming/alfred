/** Shared helpers for confirmation countdowns and redacted argument previews. */

/** Answers a request. Without an option, approval covers only this one action. */
export type ResolveConfirm = (
  requestId: string,
  approved: boolean,
  optionId?: string,
  /** Changes to a message, by field. */
  edits?: Record<string, string>,
) => void | Promise<void>;

export function computeRemainingSeconds(expiresAt: number): number {
  return Math.max(0, Math.ceil(expiresAt - Date.now() / 1000));
}

export function formatArgsPreview(
  args: Record<string, unknown>,
  maxEntries = 3,
): string {
  const entries = Object.entries(args);
  if (entries.length === 0) {
    return "";
  }
  return entries
    .slice(0, maxEntries)
    .map(([key, value]) => {
      const rendered = typeof value === "string" ? value : JSON.stringify(value);
      return `${key}: ${rendered}`;
    })
    .join(" · ");
}
