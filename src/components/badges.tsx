import { Badge } from "@/components/ui/badge";
import type { AccountStatus, LeadPriority, LeadStatus, SourceStatus } from "@/lib/types";
import { translate as tr } from "@/lib/i18n";

export const PRIORITY_LABEL: Record<LeadPriority, string> = {
  "rich-beginner": "Rich Beginner",
  "rich-experienced": "Rich Experienced",
  other: "Other",
};

export function PriorityBadge({ priority }: { priority: LeadPriority }) {
  const variant = priority === "rich-beginner" ? "success" : priority === "rich-experienced" ? "info" : "neutral";
  return <Badge variant={variant}>{PRIORITY_LABEL[priority]}</Badge>;
}

export function AccountStatusBadge({ status }: { status: AccountStatus }) {
  const variant = status === "active" ? "success" : status === "paused" ? "warning" : "danger";
  return (
    <Badge variant={variant} className="capitalize">
      <span className="size-1.5 rounded-full bg-current" />
      {status}
    </Badge>
  );
}

export function SourceStatusBadge({ status }: { status: SourceStatus }) {
  switch (status) {
    case "joined":
      return <Badge variant="success">{tr("Joined")}</Badge>;
    case "following":
      return <Badge variant="success">{tr("Following")}</Badge>;
    case "requested":
      return <Badge variant="info" title={tr("Waiting for an admin to approve — checked again from time to time")}>{tr("Request sent")}</Badge>;
    case "questions":
      return <Badge variant="warning">{tr("Join questions need your answer")}</Badge>;
    default:
      return <Badge variant="neutral">{tr("Not joined")}</Badge>;
  }
}

export function LeadStatusBadge({ status }: { status: LeadStatus }) {
  const variant =
    status === "shortlisted" ? "accent" : status === "rejected" ? "danger" : status === "completed" ? "success" : "outline";
  return (
    <Badge variant={variant} className="capitalize">
      {status}
    </Badge>
  );
}
