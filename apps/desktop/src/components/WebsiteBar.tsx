import type { WebsiteStatus } from "../lib/types";

const BUTTON_CLASS =
  "shrink-0 rounded-md border border-slate-600 px-2 py-0.5 text-[11px] font-medium text-slate-100 hover:bg-slate-800";

/** Says which website Alfred has open, since its window stays behind the others. */
export function WebsiteBar({
  website,
  onChange,
}: {
  website: WebsiteStatus | null;
  onChange: (action: "show" | "close") => void | Promise<void>;
}) {
  if (!website?.open) {
    return null;
  }
  const site = website.site || "a website";
  return (
    <div
      role="status"
      aria-label="Website"
      className="mx-4 mb-2 flex shrink-0 items-center gap-2 rounded-lg border border-sky-500/30 bg-sky-950/30 px-3 py-1.5 text-xs text-slate-200"
    >
      <span className="min-w-0 flex-1 truncate">
        {website.yours ? `${site} is yours to finish. Alfred can't see it.` : `Alfred has ${site} open.`}
      </span>
      <button type="button" onClick={() => void onChange("show")} className={BUTTON_CLASS}>
        Show window
      </button>
      <button type="button" onClick={() => void onChange("close")} className={BUTTON_CLASS}>
        Close it
      </button>
    </div>
  );
}
