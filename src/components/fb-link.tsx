import { ExternalLink } from "lucide-react";

import { useT } from "@/lib/i18n";

/**
 * "Open on Facebook" for ONE exact comment/reply (or the post itself).
 * Old records have no comment id yet: the link falls back to the post and a
 * small hint says to re-sync to get the exact comment link.
 */
export function FbLink({
  url,
  fallbackUrl,
  label,
  className = "",
  stop = true,
}: {
  /** Exact permalink of the comment/reply. */
  url?: string | null | undefined;
  /** The post link used when the exact one is missing. */
  fallbackUrl?: string | null | undefined;
  label?: string;
  className?: string;
  stop?: boolean;
}) {
  const t = useT();
  const exact = (url ?? "").trim();
  const fallback = (fallbackUrl ?? "").trim();
  const href = exact || fallback;
  if (!href) return null;
  return (
    <span className={`inline-flex flex-wrap items-center gap-x-1.5 ${className}`}>
      <a
        href={href}
        target="_blank"
        rel="noreferrer"
        onClick={stop ? (e) => e.stopPropagation() : undefined}
        className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
        title={exact ? t("Open this exact comment on Facebook") : t("Open the post on Facebook")}
      >
        {label ?? t("Open on Facebook")} <ExternalLink className="size-3" />
      </a>
      {!exact && <span className="text-[11px] text-muted-foreground">{t("Re-sync to get the exact comment link")}</span>}
    </span>
  );
}
