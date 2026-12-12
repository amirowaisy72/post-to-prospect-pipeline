import { ExternalLink } from "lucide-react";

import { useT } from "@/lib/i18n";

const POST_PATH = /\/(posts?|permalink|reel|watch|videos?|photo|stories)\//i;

/** Legacy records stored the person's profile as the comment link
 * (Priya Sharma: profile.php?id=...), so "Check it on Facebook"
 * opened only the profile. A profile link is never a comment/post. */
export function isProfileUrl(url: string | null | undefined): boolean {
  const u = (url ?? "").trim();
  if (!u || !/facebook\.com/i.test(u)) return false;
  if (/[?&](reply_)?comment_id=\d+/.test(u)) return false;
  return !POST_PATH.test(u.split(/[?#]/)[0] ?? "");
}

export const cleanFbLink = (url: string | null | undefined): string =>
  isProfileUrl(url) ? "" : (url ?? "").trim();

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
  const exact = cleanFbLink(url);
  const fallback = cleanFbLink(fallbackUrl);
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
